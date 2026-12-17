"""Cache discovery, mount detection & symlink/blob tracing (SP-02–SP-03, M1–M2).

Answers two deterministic questions with zero third-party dependencies:

* **Where is the cache?**  — :func:`discover_cache_root` applies the master
  plan §4.1 priority order and returns ``(path, rule)``; existence is *not*
  required here (the caller decides what to do with a missing root).
* **What filesystem owns a path, and is it read-only?** — :func:`read_mounts`
  parses ``/proc/mounts`` into a queryable :class:`MountTable`; the table also
  carries the ``os.access(2)`` fallback for paths on unknown mounts.

:func:`probe_cache_root` then describes one *actual* cache root in a single
non-recursive ``scandir`` pass (symlinked / bind-mounted / read-only model
dirs), which is everything SP-04's full scan needs about the root itself.

:func:`trace_chain` resolves any path link-by-link through the symlink graph
(one ``lstat`` per step, loops caught by inode identity, hard cap
:data:`MAX_HOPS`) and :func:`build_blob_index` maps every blob in a cache to
its *real* location with referrer bookkeeping, so shared blobs are never
mistaken for private ones (master plan §4.2 / §4.4, SP-03).

Rules of this module (subplans/00-index.md):

* stdlib only — never import Qt or ``huggingface_hub`` here (must run headless);
* never raise from a scanner code path on permission/IO errors — record the
  problem in ``problems`` / ``warnings`` and keep going;
* ``Path.resolve()`` is always called with ``strict=False`` and additionally
  guarded against ``RuntimeError`` (symlink loops).
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat as _stat_mod
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

try:  # POSIX flock — lock-activeness probe (ADL-19); absent on non-Unix.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX platform
    _fcntl = None

# The record types' canonical home is models.py (SP-01 shared contract); this
# module owns the *functions* that produce them and re-exports the ones its
# public API returns.
from .config import Config
from .models import (
    BlobRef,
    CacheScan,
    CacheState,
    FileEntry,
    LayoutKind,
    LinkStatus,
    ModelEntry,
    ModelRoot,
    MountInfo,
    RootKind,
    StorageTier,
    SymlinkChain,
    SymlinkHop,
)

__all__ = [
    # types (canonical home: models.py)
    "MountInfo",
    "BlobRef",
    "FileEntry",
    "LinkStatus",
    "SymlinkChain",
    "SymlinkHop",
    "CacheState",
    "StorageTier",
    "ModelEntry",
    "CacheScan",
    # SP-02 — discovery & mounts
    "MountTable",
    "CacheRootInfo",
    "read_mounts",
    "find_mount",
    "discover_cache_root",
    "is_cross_device",
    "probe_cache_root",
    # SP-03 — symlinks & blobs
    "MAX_HOPS",
    "trace_chain",
    "iter_snapshot_files",
    "resolve_snapshot_entries",
    "read_refs_sidecar",
    "build_blob_index",
    "blob_refcount_for",
    "shared_blobs_of",
    # SP-04 — state, quants, sizes & the full scan
    "GGUF_QUANT_RE",
    "WEIGHT_EXTENSIONS",
    "LOCK_FRESH_S",
    "LOCK_STALE_S",
    "classify_state",
    "detect_quants",
    "compute_sizes",
    "scan_model",
    "scan_cache",
    "format_bytes",
]

logger = logging.getLogger(__name__)

DEFAULT_PROC_MOUNTS = "/proc/mounts"
_MODEL_PREFIX = "models--"
_OCTAL_RE = re.compile(r"\\([0-7]{3})")
MAX_HOPS = 40
"""Hard cap on links followed by :func:`trace_chain` (real HF chains are ≤ 3)."""

_SIDE_CAR_SUFFIXES = (".refs", ".lock")   # bookkeeping files — never blobs (req. 7)
_INCOMPLETE_SUFFIX = ".incomplete"        # blob-but-invalid; flagged, size-excluded later
_SHARED_BLOB_MARKER = ".huggingface-shared-blobs"
# SP-04 constants ----------------------------------------------------------------
LOCK_FRESH_S = 60.0                       # a lock touched within this window counts as active (ADL-19)
LOCK_STALE_S = 24 * 3600                  # mtime older than this ⇒ ``stale_locks`` (informational, req. 3)
_CONFIG_JSON_MAX_BYTES = 256 * 1024       # req. 6: never parse a bigger config.json
_PROBLEM_LIMIT = 5                        # req. 2: ≤5 problems per model, rest collapsed


def _exists(path: Path) -> bool:
    """``Path.exists()`` with a belt-and-braces guard — scanner code never raises."""
    try:
        return path.exists()
    except (OSError, ValueError):  # pragma: no cover - exists() already guards these
        return False


# --------------------------------------------------------------------------- #
# small path helpers (never raise)
# --------------------------------------------------------------------------- #
def _decode_octal(text: str) -> str:
    """Decode ``/proc/mounts`` octal escapes (``\\040``→space, ``\\134``→backslash…).

    Applied to already-split fields, so a decoded space can never corrupt the
    field boundaries.
    """
    return _OCTAL_RE.sub(lambda m: chr(int(m.group(1), 8)), text)


def _abs_path(value: str | os.PathLike[str]) -> Path:
    """``expanduser`` + absolute, mirroring ``config._norm``."""
    return Path(os.path.abspath(os.path.expanduser(str(value))))


def _resolve_lenient(path: Path) -> Path:
    """``resolve(strict=False)``, degrading to an absolute path on loops/errors."""
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):  # e.g. symlink loop — never raise
        return Path(os.path.abspath(path))


def _is_within(child: Path, parent: Path) -> bool:
    """Component-wise containment (``/home/a`` is *not* within ``/home/ab``)."""
    try:
        return child == parent or parent in child.parents
    except TypeError:  # pragma: no cover - defensive
        return False


# --------------------------------------------------------------------------- #
# Mount table (SP-02 req. 1–4)
# --------------------------------------------------------------------------- #
class MountTable:
    """``/proc/mounts`` as queryable facts.

    * Entries keep file order; a later line for the same mountpoint REPLACES an
      earlier one (last mount wins at a path, like the kernel).
    * :meth:`for_path` does a longest-mountpoint-prefix match, component-wise,
      on the **resolved real path** of the query.
    * ``is_bind`` is derived from whole-table knowledge: True when the same
      device string appears for more than one mountpoint, or fstype is
      ``none``/``bind``.  (Known artifact: pseudo filesystems that share a
      device name — ``tmpfs``, ``udev``… — get flagged too; harmless there.)
    """

    def __init__(
        self,
        entries: tuple[MountInfo, ...] | list[MountInfo] = (),
        warnings: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.warnings: list[str] = [str(w) for w in warnings]

        by_mountpoint: dict[str, MountInfo] = {}
        for info in entries:
            if info.mountpoint is None:  # defensive: nothing to key on
                continue
            by_mountpoint[str(info.mountpoint)] = info  # later line wins

        device_counts: dict[str, int] = {}
        for info in by_mountpoint.values():
            if info.device:
                device_counts[info.device] = device_counts.get(info.device, 0) + 1

        self._infos: list[MountInfo] = []
        self._prepared: list[tuple[tuple[str, ...], MountInfo]] = []
        for info in by_mountpoint.values():
            is_bind = info.fstype in ("none", "bind") or (
                bool(info.device) and device_counts.get(info.device, 0) > 1
            )
            if is_bind != info.is_bind:
                info = replace(info, is_bind=is_bind)
            self._infos.append(info)
            if info.mountpoint is not None:
                self._prepared.append((info.mountpoint.parts, info))
        # Longest match first lets for_path() stop at the first hit.
        self._prepared.sort(key=lambda pair: len(pair[0]), reverse=True)

    # -- container basics ---------------------------------------------------- #
    def __len__(self) -> int:
        return len(self._infos)

    def __iter__(self):
        return iter(self._infos)

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"MountTable(entries={len(self._infos)}, warnings={len(self.warnings)})"

    def mountpoints(self) -> list[Path]:
        """All distinct mountpoints, in (first-seen) file order."""
        return [info.mountpoint for info in self._infos if info.mountpoint is not None]

    # -- queries -------------------------------------------------------------- #
    def for_path(self, path: str | os.PathLike[str]) -> MountInfo | None:
        """Mount covering ``path`` (longest prefix on the resolved path), else ``None``."""
        parts = _resolve_lenient(Path(path)).parts
        for mp_parts, info in self._prepared:
            if len(mp_parts) <= len(parts) and parts[: len(mp_parts)] == mp_parts:
                return info
        return None

    def is_read_only(self, path: str | os.PathLike[str]) -> bool:
        """True if the matched mount says ``ro``.

        Unknown mount → fall back to ``access(2)`` for an *existing* path;
        a missing path on an unknown mount is assumed writable (False).
        """
        info = self.for_path(path)
        if info is not None:
            return info.read_only
        p = Path(path)
        try:
            if p.exists():
                return not os.access(p, os.W_OK)
        except OSError:
            pass
        return False

    def is_mountpoint(self, path: str | os.PathLike[str]) -> bool:
        """``os.path.ismount(path)`` OR the path equals a table mountpoint."""
        norm = os.path.abspath(path)
        if any(str(mp) == norm for mp in self.mountpoints()):
            return True
        try:
            return bool(os.path.ismount(norm))
        except OSError:  # pragma: no cover - ismount swallows errors itself
            return False


# --------------------------------------------------------------------------- #
# parsing (SP-02 req. 1)
# --------------------------------------------------------------------------- #
def read_mounts(path: str | Path = DEFAULT_PROC_MOUNTS) -> MountTable:
    """Parse a mounts-format file (default ``/proc/mounts``). Never raises.

    Each line is ``device mountpoint fstype options [dump pass]`` with octal
    escapes in the first four fields.  Blank lines are skipped silently;
    malformed non-blank lines are skipped *and* reported in
    ``MountTable.warnings``.  A missing/unreadable file yields an empty table
    plus one warning.
    """
    warnings: list[str] = []
    try:
        # read_text (not open) so the SP-03 acceptance grep for blob-content
        # reads over scanner.py stays unambiguous; same bytes, same error mode.
        raw_lines = Path(path).read_text(
            encoding="utf-8", errors="surrogateescape"
        ).splitlines(keepends=True)
    except OSError as exc:
        warnings.append(f"cannot read mount table {path!r}: {exc}; assuming no mounts")
        return MountTable(entries=(), warnings=warnings)

    entries: list[MountInfo] = []
    for lineno, line in enumerate(raw_lines, start=1):
        text = line.rstrip("\n")
        if not text.strip():
            continue  # blank padding is normal — silent skip
        fields = text.split()
        if len(fields) < 4:
            warnings.append(f"{path}:{lineno}: malformed mount line skipped: {text!r}")
            continue
        device, mountpoint, fstype, options_str = (_decode_octal(f) for f in fields[:4])
        options = tuple(options_str.split(",")) if options_str else ()
        entries.append(
            MountInfo(
                device=device,
                mountpoint=Path(mountpoint),
                fstype=fstype,
                options=options,
                read_only="ro" in options,  # membership, not substring (no 'remount-ro' trap)
            )
        )
    return MountTable(entries=entries, warnings=warnings)


def find_mount(
    path: str | os.PathLike[str], mounts: MountTable | None = None
) -> MountInfo | None:
    """Convenience: the mount covering ``path``; reads ``/proc/mounts`` if no table given."""
    table = mounts if mounts is not None else read_mounts()
    return table.for_path(path)


def is_cross_device(
    a: str | os.PathLike[str],
    b: str | os.PathLike[str],
    mounts: MountTable | None = None,
) -> bool:
    """True when ``a`` and ``b`` live on different devices. Never raises.

    Compares ``st_dev``; if a path cannot be stat'ed (e.g. broken symlink)
    falls back to comparing the matched :class:`MountInfo` devices from
    ``mounts``.  Anything unresolved/unknown ⇒ False (no raise).
    """
    try:
        dev_a = os.stat(a).st_dev
        dev_b = os.stat(b).st_dev
    except OSError:
        if mounts is None:
            return False
        info_a, info_b = mounts.for_path(a), mounts.for_path(b)
        if info_a is None or info_b is None or not info_a.device or not info_b.device:
            return False
        return info_a.device != info_b.device
    return dev_a != dev_b


# --------------------------------------------------------------------------- #
# discovery (SP-02 req. 5–8)
# --------------------------------------------------------------------------- #
def discover_cache_root(
    config: "Config | None" = None,
    env: dict[str, str] | os._Environ[str] | None = None,
) -> tuple[Path, str]:
    """Locate the HF cache root.  First hit wins; returns ``(path, rule)``.

    Priority (master plan §4.1), empty-string env vars count as unset:

    1. ``config.cache_root_override``           → ``"config_override"``
    2. ``HF_HUB_CACHE``                         → ``"env:HF_HUB_CACHE"``
    3. ``HF_HOME/hub``                          → ``"env:HF_HOME"``
    4. ``HUGGINGFACE_HUB_CACHE``                → ``"env:HUGGINGFACE_HUB_CACHE"``
    5. ``XDG_CACHE_HOME/huggingface/hub``       → ``"env:XDG_CACHE_HOME"``
    6. ``~/.cache/huggingface/hub``             → ``"default"``

    Paths are expanduser'd and made absolute; existence is NOT checked here.
    """
    if env is None:
        env = os.environ

    def pick(value: str | None) -> Path | None:
        return _abs_path(value) if value else None  # None and "" both mean unset

    if config is not None:
        override = getattr(config, "cache_root_override", None)
        path = pick(override)
        if path is not None:
            return path, "config_override"

    path = pick(env.get("HF_HUB_CACHE"))
    if path is not None:
        return path, "env:HF_HUB_CACHE"

    hf_home = env.get("HF_HOME")
    if hf_home:
        return _abs_path(Path(hf_home) / "hub"), "env:HF_HOME"

    path = pick(env.get("HUGGINGFACE_HUB_CACHE"))
    if path is not None:
        return path, "env:HUGGINGFACE_HUB_CACHE"

    xdg = env.get("XDG_CACHE_HOME")
    if xdg:
        return _abs_path(Path(xdg) / "huggingface" / "hub"), "env:XDG_CACHE_HOME"

    return Path.home() / ".cache" / "huggingface" / "hub", "default"


@dataclass
class CacheRootInfo:
    """One-shot description of a cache root's arrangement (SP-02 req. 6).

    ``symlinked_models`` holds ``(dirname, resolved_target)`` for model dirs
    whose symlink target escapes the cache root — i.e. models already moved
    out by *Move & Symlink* tiering.
    """

    path: Path                                   # as given (may be a symlink)
    exists: bool = False
    real_path: Path | None = None                # resolved target of `path`
    is_symlink: bool = False                     # the root itself is a symlink
    is_mountpoint: bool = False                  # kernel mount OR table match
    mount: MountInfo | None = None
    read_only: bool = False
    model_count: int = 0
    symlinked_models: list[tuple[str, Path]] = field(default_factory=list)
    bind_mounted_models: list[str] = field(default_factory=list)  # own-model-dir mounts
    readonly_models: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def probe_cache_root(
    path: str | os.PathLike[str], mounts: MountTable | None = None
) -> CacheRootInfo:
    """Describe one cache root without walking into models (req. 8).

    Performs a **single, non-recursive** ``scandir`` of the cache root only —
    intended to finish in well under 50 ms even on huge caches.  Every stat /
    readlink / scan error is recorded in :attr:`CacheRootInfo.problems`.
    """
    root = Path(path)
    table = mounts if mounts is not None else read_mounts()
    info = CacheRootInfo(path=root)

    try:
        info.exists = root.exists()
        info.is_symlink = root.is_symlink()
    except OSError as exc:
        info.problems.append(f"cannot stat cache root {root}: {exc}")

    if not info.exists:
        info.problems.append(f"cache root does not exist: {root}")

    info.real_path = _resolve_lenient(root)
    info.mount = table.for_path(root)
    info.read_only = table.is_read_only(root)
    try:
        info.is_mountpoint = table.is_mountpoint(root)
    except OSError as exc:  # pragma: no cover - is_mountpoint swallows errors
        info.problems.append(f"cannot check mountpoint status of {root}: {exc}")

    if not info.exists:
        return info

    root_is_mount = False  # kernel-level fact for the bind-mounted-model check
    try:
        root_is_mount = os.path.ismount(root)
    except OSError as exc:
        info.problems.append(f"cannot check whether {root} is a mountpoint: {exc}")

    parent_mounted_for_models = root_is_mount  # model dirs count as bind-mounted only when the *parent* is not

    try:
        scanner = os.scandir(root)
    except OSError as exc:
        info.problems.append(f"cannot open cache root for scanning: {exc}")
        return info

    with scanner:
        while True:
            try:
                entry = next(scanner)
            except StopIteration:
                break
            except OSError as exc:
                info.problems.append(f"cache root scan interrupted at {root}: {exc}")
                break
            name = entry.name
            if not name.startswith(_MODEL_PREFIX):
                continue
            info.model_count += 1
            try:
                _probe_model_dir(entry, table, root, info,
                                 parent_mounted_for_models=parent_mounted_for_models)
            except OSError as exc:
                info.problems.append(f"cannot inspect {name}: {exc}")
    return info


def _probe_model_dir(
    entry: os.DirEntry[str],
    table: MountTable,
    root: Path,
    info: CacheRootInfo,
    *,
    parent_mounted_for_models: bool,
) -> None:
    """Classify one ``models--*`` directory into the probe result (req. 6–7).

    Raises whatever ``os`` raises; the caller records it as a problem.
    """
    name = entry.name
    real_root = info.real_path if info.real_path is not None else _resolve_lenient(root)

    # Symlinked model dir whose target escapes the cache root ⇒ tiering state.
    if entry.is_symlink():
        raw_target = os.readlink(entry.path)
        target = Path(raw_target) if os.path.isabs(raw_target) else entry.path.parent / raw_target
        resolved_target = _resolve_lenient(target)
        if not _is_within(resolved_target, real_root):
            info.symlinked_models.append((name, resolved_target))

    # Bind-mounted model dir: its own mount while the cache root is not one.
    if not parent_mounted_for_models and os.path.ismount(entry.path):
        info.bind_mounted_models.append(name)

    # Read-only classification (mount-level; access(2) fallback lives in the table).
    if table.is_read_only(entry.path):
        info.readonly_models.append(name)


# --------------------------------------------------------------------------- #
# Symlinks & blobs (SP-03, milestone M2)
# --------------------------------------------------------------------------- #
def trace_chain(path: os.PathLike[str] | str) -> SymlinkChain:
    """Resolve ``path`` through the symlink graph link by link (req. 1–2).

    * one :func:`os.lstat` per step, so no link is ever followed implicitly;
      every visited ``(st_dev, st_ino)`` pair — links *and* resolved targets —
      goes into ``visited``, which catches loops that path comparison would miss
      (a → b → a revisits the same inode even when spelled differently);
    * the raw ``readlink`` target is kept verbatim in
      :attr:`~hf_analyst.models.SymlinkHop.raw_target`; the next step is computed
      textually — ``parent / raw`` for relative targets, ``Path(raw)`` for
      absolute ones — and normalized with :func:`os.path.normpath` (textual only,
      **no** syscall; ADL-15).  ``Path.resolve()`` per hop would hide hops;
      ``hop_count`` is the number of links traversed, not path depth (ADL-4);
    * statuses: 0 hops → ``REAL``, 1 → ``SYMLINK``, ≥2 → ``CASCADED``; final
      target missing → ``BROKEN``; inode revisited **or** :data:`MAX_HOPS`
      exceeded → ``LOOP``; ``PermissionError`` while traversing → ``DENIED``
      (message in ``error``);
    * never raises: every ``OSError`` becomes a status + ``error`` string.

    ``cross_device`` compares ``st_dev(start.parent)`` with
    ``st_dev(final_target)`` and is only computed when the final target exists
    (guarded; falls back to ``False``).
    """
    start = Path(path)
    chain = SymlinkChain(start=start, status=LinkStatus.REAL)
    visited: set[tuple[int, int]] = set()
    current: Path = start
    reached_real = False

    while True:
        if len(chain.hops) >= MAX_HOPS:
            chain.status = LinkStatus.LOOP
            chain.error = f"exceeded MAX_HOPS={MAX_HOPS}"
            break
        try:
            st = os.lstat(current)
        except PermissionError as exc:
            chain.status = LinkStatus.DENIED
            chain.error = str(exc)
            break
        except OSError as exc:
            # The step vanished (or was never there): the chain is broken.
            chain.status = LinkStatus.BROKEN
            chain.error = str(exc)
            break
        key = (st.st_dev, st.st_ino)
        if key in visited:
            chain.status = LinkStatus.LOOP
            chain.error = f"revisited inode {key[0]}:{key[1]}"
            break
        visited.add(key)
        if not _stat_mod.S_ISLNK(st.st_mode):
            reached_real = True  # real file or directory — trace ends here
            break
        try:
            raw = os.readlink(current)
        except PermissionError as exc:
            chain.status = LinkStatus.DENIED
            chain.error = str(exc)
            break
        except OSError as exc:
            chain.status = LinkStatus.BROKEN
            chain.error = str(exc)
            break
        target = Path(raw) if os.path.isabs(raw) else current.parent / raw
        resolved = Path(os.path.normpath(str(target)))  # textual only (ADL-15)
        chain.hops.append(
            SymlinkHop(path=current, raw_target=raw, resolved=resolved, exists=_exists(resolved))
        )
        current = resolved

    n = len(chain.hops)
    if reached_real:
        if n == 0:
            chain.status = LinkStatus.REAL
        elif n == 1:
            chain.status = LinkStatus.SYMLINK
        else:
            chain.status = LinkStatus.CASCADED
    # final_target: last hop's resolved target, or the start itself when REAL (req. 1)
    chain.final_target = chain.hops[-1].resolved if n else start
    chain.final_exists = True if reached_real else _exists(chain.final_target)

    if chain.cross_device is False and chain.final_exists and chain.final_target is not None:
        try:
            dev_start = os.stat(start.parent).st_dev
            dev_final = os.stat(chain.final_target).st_dev
            chain.cross_device = dev_start != dev_final
        except OSError:
            chain.cross_device = False  # never raise (req. 1)
    return chain


def _snapshot_commit_dirs(snapshots_root: Path) -> list[Path]:
    """Sorted commit directories under ``snapshots/`` (missing/unreadable → [])."""
    try:
        entries = sorted(os.scandir(snapshots_root), key=lambda e: e.name)
    except OSError:
        return []
    # is_dir() follows symlinks by design; an unreadable entry reports False.
    return [Path(e.path) for e in entries if e.is_dir()]


def _walk_snapshot(snapshot_dir: Path) -> list[tuple[Path, str]]:
    """Every non-directory entry under ``snapshot_dir`` as ``(path, rel_path)``.

    ``os.scandir``-based walk with ``follow_symlinks=False`` semantics: symlinked
    *directories* are entries too (never descended into), broken symlinks and
    hidden files included.  Unreadable directories are skipped silently — the
    list simply comes back shorter; this helper never raises (req. 3).
    """
    out: list[tuple[Path, str]] = []
    stack: list[tuple[Path, str]] = [(snapshot_dir, "")]
    while stack:
        current, rel_base = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            rel = f"{rel_base}/{entry.name}" if rel_base else entry.name
            if entry.is_dir(follow_symlinks=False):
                stack.append((Path(entry.path), rel))
            else:
                out.append((Path(entry.path), rel))
    return out


def iter_snapshot_files(model_dir: os.PathLike[str] | str) -> list[Path]:
    """All files & symlinks (incl. broken, hidden) under ``snapshots/<commit>/**``.

    One list per model across *all* commits present; directories excluded,
    symlinked directories not followed (req. 3).  Missing/empty ``snapshots/``
    → ``[]``.  Sorted by path string for deterministic output.
    """
    model_dir = Path(model_dir)
    files: list[Path] = []
    for commit_dir in _snapshot_commit_dirs(model_dir / "snapshots"):
        files.extend(path for path, _rel in _walk_snapshot(commit_dir))
    return sorted(files, key=str)


def resolve_snapshot_entries(model_dir: os.PathLike[str] | str) -> list[FileEntry]:
    """Same walk as :func:`iter_snapshot_files`, but with traced chains + sizes.

    One :class:`~hf_analyst.models.FileEntry` per snapshot entry: ``rel_path``
    relative to its ``snapshots/<commit>/``, the full :func:`trace_chain`
    result, and ``size`` = ``st_size`` of the final target when it exists,
    else 0 (req. 4).  ``quant`` / ``is_weight`` stay at their defaults —
    SP-04's ``detect_quants`` owns filling them in.
    """
    model_dir = Path(model_dir)
    entries: list[FileEntry] = []
    for commit_dir in _snapshot_commit_dirs(model_dir / "snapshots"):
        for path, rel in sorted(_walk_snapshot(commit_dir), key=lambda t: t[1]):
            chain = trace_chain(path)
            size = 0
            if chain.final_exists and chain.final_target is not None:
                try:
                    size = os.stat(chain.final_target).st_size
                except OSError:
                    size = 0
            entries.append(
                FileEntry(rel_path=rel, snapshot_path=path, chain=chain, size=size)
            )
    return entries


def read_refs_sidecar(blob_path: os.PathLike[str] | str) -> list[str]:
    """Read ``<blob>.refs`` — HF's advisory refcount bookkeeping (req. 5).

    Returns the newline-separated ``models--…/blobs/<sha>`` lines with blanks
    and ``#`` comments stripped, in file order.  Missing, unreadable or
    non-UTF-8 sidecar → ``[]``; never raises.
    """
    sidecar = Path(str(Path(blob_path)) + ".refs")
    try:
        text = sidecar.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def build_blob_index(
    cache_root: os.PathLike[str] | str,
    *,
    problems: list[str] | None = None,
) -> dict[Path, BlobRef]:
    """Map every blob of the cache to its **real** path with refcounts (req. 6–7).

    Keys are real blob paths after symlink resolution; values are
    :class:`~hf_analyst.models.BlobRef` records:

    * the hub store ``blobs/<xx>/<sha>`` is enumerated first — sidecars
      (``*.refs``, ``*.lock``) and marker files such as
      ``.huggingface-shared-blobs`` are never blobs (req. 7);
    * every ``models--*/blobs/*`` entry is resolved with :func:`trace_chain`;
      its *unresolved* path (``"<dirname>/blobs/<sha>"``) joins the target's
      referrer set — a classic real blob therefore self-references (refcount 1);
    * each hub blob's ``<blob>.refs`` sidecar is **unioned** into the same sets
      (deduped), so neither a missing sidecar nor a vanished symlink undercounts;
    * broken model-blob symlinks are recorded (size 0 + note in ``problems``,
      when given) instead of dropped; ``*.incomplete`` files get
      :attr:`~hf_analyst.models.BlobRef.is_incomplete` and deliberately carry no
      referrer (no HF symlink can point at them yet);
    * hub blobs without any referrer keep ``refcount=0`` — they are orphans and
      therefore reclaimable.

    Metadata only: ``lstat``/``readlink``/``scandir``, ``os.stat`` for sizes and
    the small ``.refs`` text files — **zero bytes of blob content are read**
    (req. 9).  Keys are emitted sorted, so repeated runs give identical dicts.

    ``problems`` is an optional caller-owned list collecting human-readable
    anomalies found while recording (currently: broken blob links); it keeps the
    contract ``build_blob_index(cache_root) -> dict[Path, BlobRef]`` intact for
    callers that don't care (ADL-16).
    """
    root = Path(cache_root)

    def note(msg: str) -> None:
        if problems is not None:
            problems.append(msg)

    # real path -> {referrer strings} / sizes / flags
    referrers: dict[Path, set[str]] = {}
    sizes: dict[Path, int] = {}
    hub_members: set[Path] = set()
    incomplete: set[Path] = set()

    # -- 1. the hub-level shared-blob store: blobs/<xx>/<sha> --------------- #
    store_root = root / "blobs"
    if _exists(store_root):
        try:
            subdirs = sorted(os.scandir(store_root), key=lambda e: e.name)
        except OSError as exc:
            note(f"unreadable hub blob store {store_root}: {exc}")
            subdirs = []
        for sd in subdirs:
            # Only <xx>/ directories hold blobs; the .huggingface-shared-blobs
            # marker (and any stray file at this level) is skipped (req. 7).
            if not sd.is_dir():
                continue
            try:
                blob_files = sorted(os.scandir(sd.path), key=lambda e: e.name)
            except OSError as exc:
                note(f"unreadable hub blob dir {sd.path}: {exc}")
                continue
            for bf in blob_files:
                if bf.name.endswith(_SIDE_CAR_SUFFIXES):
                    continue  # *.refs / *.lock — never blobs (req. 7)
                real = Path(bf.path)
                hub_members.add(real)
                try:
                    sizes[real] = bf.stat(follow_symlinks=False).st_size
                except OSError:
                    pass  # size stays 0 in the assembled record
                if bf.name.endswith(_INCOMPLETE_SUFFIX):
                    incomplete.add(real)
                referrers.setdefault(real, set()).update(read_refs_sidecar(real))

    # -- 2. every model's own blobs/ directory ------------------------------ #
    try:
        model_entries = sorted(root.glob(f"{_MODEL_PREFIX}*"), key=str)
    except OSError as exc:  # pragma: no cover - glob rarely raises
        note(f"cannot list model dirs under {root}: {exc}")
        model_entries = []
    for model_dir in model_entries:
        # is_dir() follows symlinks, so Move & Symlink'd model dirs are indexed too;
        # only stray non-directory entries named models--… are skipped.
        if not model_dir.is_dir():
            continue
        try:
            blob_files = sorted(os.scandir(model_dir / "blobs"), key=lambda e: e.name)
        except OSError:
            continue  # no blobs/ (or unreadable) — nothing to index for this model
        for bf in blob_files:
            if bf.name.endswith(_SIDE_CAR_SUFFIXES):
                continue  # sidecars are never blobs (req. 7)
            entry_path = Path(bf.path)
            referrer = f"{model_dir.name}/blobs/{bf.name}"
            chain = trace_chain(entry_path)
            if not chain.final_exists:
                # Broken model-blob symlink: record it, never drop it (req. 6).
                target = chain.final_target or entry_path
                referrers.setdefault(target, set()).add(referrer)
                note(f"broken blob symlink {referrer} -> {target}")
                continue
            real = chain.final_target
            assert real is not None  # narrowed by final_exists above
            try:
                sizes[real] = os.stat(real).st_size
            except OSError:
                pass
            if bf.name.endswith(_INCOMPLETE_SUFFIX):
                incomplete.add(real)
                # Flagged blob-but-invalid: no referrer of its own (req. 7).
                referrers.setdefault(real, set())
            else:
                referrers.setdefault(real, set()).add(referrer)

    # -- 3. assemble deterministic BlobRef records -------------------------- #
    index: dict[Path, BlobRef] = {}
    for key in sorted(hub_members | referrers.keys()):
        refs = tuple(sorted(referrers.get(key, ())))
        index[key] = BlobRef(
            path=key,
            size=sizes.get(key, 0),
            referrers=refs,
            refcount=len(refs),
            shared=len(refs) > 1,
            is_incomplete=key in incomplete,
            is_hub_blob=key in hub_members,
        )
    return index


def _model_blob_targets(model_entry: "ModelEntry", index: dict[Path, BlobRef]) -> list[Path]:
    """Distinct real blob paths this model's own ``blobs/`` entries reference.

    Matched via the referrer strings built by :func:`build_blob_index` (they are
    cache-root-relative, so a symlinked/moved model dir still matches its
    ``dirname``).  Sorted for determinism; empty when the entry was never in the
    index or ``model_entry.files`` hasn't been filled yet.
    """
    prefix = f"{model_entry.dirname}/blobs/"
    found: set[Path] = set()
    for real_path, blob_ref in index.items():
        if any(ref.startswith(prefix) for ref in blob_ref.referrers):
            found.add(real_path)
    return sorted(found, key=str)


def blob_refcount_for(model_entry: "ModelEntry", index: dict[Path, BlobRef]) -> int:
    """Sum of ``refcount`` over the distinct real blobs ``model_entry`` references.

    A coupling score for SP-04/SP-08/SP-09: a fully private model sums to its
    blob count (each refcount 1), while every hub blob shared with *k*-1 other
    models contributes *k* — from each landing model's point of view.  Use
    ``index[blob].referrers`` directly when you need the individual sharers.
    """
    return sum(index[t].refcount for t in _model_blob_targets(model_entry, index))


def shared_blobs_of(model_entry: "ModelEntry", index: dict[Path, BlobRef]) -> list[Path]:
    """Real blob paths referenced by ``model_entry`` that **other** referrers share.

    Referrer-accurate counterpart of the structural check ``hop_count >= 2``:
    consults the index so a shared classic blob (if ever created) is caught too.
    Sorted; SP-04 fills ``ModelEntry.shared_blobs`` from these paths' names.
    """
    return [
        t for t in _model_blob_targets(model_entry, index)
        if index[t].shared
    ]


# --------------------------------------------------------------------------- #
# State classifier (SP-04 req. 1–3)
# --------------------------------------------------------------------------- #
def _collapse_problems(problems: list[str]) -> list[str]:
    """Req. 2: at most :data:`_PROBLEM_LIMIT` entries; the rest become one line."""
    if len(problems) <= _PROBLEM_LIMIT:
        return list(problems)
    return [*problems[: _PROBLEM_LIMIT - 1], f"\u2026 and {len(problems) - (_PROBLEM_LIMIT - 1)} more"]


def _chain_labels(chains, files) -> list[tuple[str | None, SymlinkChain]]:
    """Normalise the ``chains`` argument to ``(label, chain)`` pairs.

    Accepts a mapping (rel_path → chain — the :class:`ModelEntry` shape), a
    plain sequence of chains, or ``None`` (then each file's own ``.chain`` is
    used with its ``rel_path`` as label).  Sequence entries get ``None`` labels;
    problem strings fall back to the chain start's basename.
    """
    out: list[tuple[str | None, SymlinkChain]] = []
    if chains is None:
        for f in files or ():
            if f.chain is not None:
                out.append((f.rel_path, f.chain))
    elif isinstance(chains, Mapping):
        out.extend((str(k), c) for k, c in chains.items())
    else:
        for c in chains:
            if c is not None:
                out.append((None, c))
    return out


def _chain_label(label: str | None, chain: SymlinkChain) -> str:
    """Best human identifier for a chain in a problem string."""
    if label:
        return label
    start = chain.start
    if start is not None:
        return Path(start).name
    return "<unknown>"


def _read_ref_map(model_dir: Path) -> dict[str, str]:
    """``refs/<name>`` → commit hash (text stripped); missing/unreadable → {}."""
    refs: dict[str, str] = {}
    try:
        entries = sorted(os.scandir(model_dir / "refs"), key=lambda e: e.name)
    except OSError:
        return refs
    for entry in entries:
        if not entry.is_file():
            continue
        try:
            refs[entry.name] = Path(entry.path).read_text(encoding="utf-8", errors="replace").strip()
        except (OSError, ValueError):
            refs[entry.name] = ""
    return refs


def _snapshot_is_usable(snapshots_root: Path, commit: str) -> bool:
    """Req. 4's "missing/empty": the commit dir must exist AND hold ≥1 entry."""
    if not commit:
        return False
    try:
        with os.scandir(snapshots_root / commit) as scanner:
            return next(scanner, None) is not None  # one entry suffices; no materialisation
    except OSError:
        return False


def _lock_is_active(lock: Path, now: float | None = None) -> bool:
    """ADL-19: does this lock file indicate a *live* download?

    Active when either signal fires:

    * the file is **held** by another process (a non-blocking ``LOCK_EX`` flock
      probe fails — briefly taking and releasing the lock on an unheld file is
      harmless), or
    * its mtime is newer than :data:`LOCK_FRESH_S` seconds (a download just
      touched it, e.g. cross-process flock not observable from here).

    huggingface_hub 1.x/xet leaves ``<sha>.lock`` files behind **permanently**
    after completed downloads — the live cache proved it (27 lock files, none
    held, 1.9–106 h old).  Literal "presence alone ⇒ PARTIAL" would paint every
    healthy cache amber forever and contradicts SP-04's own acceptance (live:
    all 4 models COMPLETE), hence this refinement.

    A lock that cannot be stat'ed or probed is *not* active (it may have just
    vanished; better a debug log than a false alarm).
    """
    try:
        st = os.stat(lock)
    except OSError:
        logger.debug("lock %s: stat failed — treated as inactive", lock)
        return False
    if now is None:
        now = time.time()
    if (now - st.st_mtime) < LOCK_FRESH_S:
        return True
    if _fcntl is None:
        return False
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        logger.debug("lock %s: open failed — treated as inactive", lock)
        return False
    try:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError:
            return True  # held by somebody else → an active download/write
        return False
    finally:
        os.close(fd)


def _find_incomplete_files(
    model_dir: Path,
    blobs_index: Mapping[Path, BlobRef] | None = None,
    locks: Sequence[Path] = (),
) -> list[str]:
    """Every ``*.incomplete`` attributable to this model, sorted + deduped (req. 6).

    Three sources are unioned:

    1. a recursive walk of the model's own ``blobs/`` directory;
    2. blob-index records flagged :attr:`BlobRef.is_incomplete` whose referrers
       name this model (defensive — ADL-17 says incompletes carry no referrer);
    3. lock files ``<sha>.lock``: a same-stem ``<sha>.incomplete`` in the index
       ties that partial download to this model even before any blob file exists.

    Display strings are model-dir-relative when possible ("blobs/<sha>.incomplete").
    """
    found: set[str] = set()
    blobs_dir = model_dir / "blobs"

    def display(p: Path) -> str:
        try:
            return str(p.relative_to(model_dir))
        except ValueError:
            return str(p)

    stack: list[Path] = [blobs_dir]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
            elif entry.name.endswith(_INCOMPLETE_SUFFIX):
                found.add(display(Path(entry.path)))

    index = blobs_index or {}
    prefix = f"{model_dir.name}/blobs/"
    for real, ref in index.items():
        if ref.is_incomplete and any(r.startswith(prefix) for r in ref.referrers):
            found.add(display(Path(real)))

    for lock in locks:
        name = Path(lock).name
        if not name.endswith(".lock"):
            continue
        stem = f"{name[: -len('.lock')]}{_INCOMPLETE_SUFFIX}"
        for real in index:
            if real.name == stem:
                found.add(display(Path(real)))
    return sorted(found)


def classify_state(
    model_dir: os.PathLike[str] | str,
    files=None,
    chains=None,
    blobs=None,
    locks=(),
) -> tuple[CacheState, list[str]]:
    """Classify one ``models--*`` directory (req. 1; precedence first-match-wins).

    Returns ``(state, problems)`` with problems already collapsed to at most
    :data:`_PROBLEM_LIMIT` entries (req. 2), ready for :attr:`ModelEntry.problems`.

    Precedence table (each row's problem prefix in the string):

    #. directory unreadable → ``ABORTED`` "unreadable model directory"
    #. any chain LOOP/DENIED → ``ABORTED`` "symlink loop:" / "permission denied:"
    #. any chain BROKEN → ``ABORTED`` "broken symlink:"
    #. ``refs/*`` present but the referenced snapshot missing/empty → ``ABORTED``
       "ref points to missing snapshot:"  (fires when *any* ref is unusable —
       literal reading of the table; multi-branch caches with pruned refs get
       flagged for human review)
    #. no snapshots, no refs and no blob entries → ``UNKNOWN`` "not a Hugging
       Face model directory"  (also when only an empty ``snapshots/`` shell exists —
       the req.-1 note folds into this rule)
    #. any ``*.incomplete`` (model blobs / attributed hub blobs / lock-stem match)
       → ``PARTIAL`` "incomplete download:"
    #. any **active** lock (ADL-19: held via flock or touched <60 s ago) →
       ``PARTIAL`` "download lock present:" — idle leftovers do *not* fire
    #. no commit snapshots and no refs (but blobs exist) → ``ABORTED``
       "empty snapshots directory"
    #. at least one snapshot but zero weight files among them → ``ABORTED``
       "no weight files found"  (weights per :data:`WEIGHT_EXTENSIONS`)
    #. otherwise → ``COMPLETE`` with no problems.

    ``files`` are the traced :class:`FileEntry` list, ``chains`` a mapping or
    sequence of :class:`SymlinkChain` (or ``None`` → derived from ``files``),
    ``blobs`` the :func:`build_blob_index` map and ``locks`` all lock paths found
    for this model.  Never raises on IO errors.
    """
    path = Path(model_dir)

    # -- rule 1: the directory itself must be readable -----------------------
    try:
        with os.scandir(path):
            pass
    except OSError as exc:
        logger.debug("classify_state(%s): unreadable (%s)", path, exc)
        return CacheState.ABORTED, [f"unreadable model directory ({exc})"]

    # -- rules 2 & 3: chain health outranks everything structural ------------
    items = _chain_labels(chains, files)
    loops, denied, broken = [], [], []
    for label, ch in items:
        shown = _chain_label(label, ch)
        if ch.status is LinkStatus.LOOP:
            loops.append(f"symlink loop: {shown}")
        elif ch.status is LinkStatus.DENIED:
            denied.append(f"permission denied: {shown}")
        elif ch.status is LinkStatus.BROKEN:
            broken.append(f"broken symlink: {shown}")
    if loops or denied:
        return CacheState.ABORTED, _collapse_problems(sorted(loops) + sorted(denied))
    if broken:
        return CacheState.ABORTED, _collapse_problems(sorted(broken))

    # -- structural facts ------------------------------------------------------
    snapshots_root = path / "snapshots"
    commit_dirs = _snapshot_commit_dirs(snapshots_root)
    ref_map = _read_ref_map(path)
    try:
        with os.scandir(path / "blobs") as scanner:
            has_blob_entries = next(scanner, None) is not None
    except OSError:
        has_blob_entries = False

    # -- rule 4: refs pointing at missing/empty snapshots ----------------------
    if ref_map:
        missing = [
            f"ref points to missing snapshot: {name}={commit[:12]}"
            for name, commit in sorted(ref_map.items())
            if not _snapshot_is_usable(snapshots_root, commit)
        ]
        if missing:
            return CacheState.ABORTED, _collapse_problems(missing)

    # -- rule 5 (+ its note): nothing HF-shaped here ---------------------------
    if not commit_dirs and not ref_map and not has_blob_entries:
        return CacheState.UNKNOWN, ["not a Hugging Face model directory"]

    lock_paths = [
        Path(x) for x in locks
        if str(x).endswith(".lock")  # rule table says (*.lock)
    ]

    # -- rule 6: incomplete downloads -------------------------------------------
    incompletes = _find_incomplete_files(path, blobs or {}, lock_paths)
    if incompletes:
        return CacheState.PARTIAL, _collapse_problems(
            [f"incomplete download: {p}" for p in incompletes]
        )

    # -- rule 7: ACTIVE download locks only (ADL-19) -----------------------------
    now = time.time()
    active_locks = sorted(p.name for p in lock_paths if _lock_is_active(p, now))
    if active_locks:
        return CacheState.PARTIAL, _collapse_problems(
            [f"download lock present: {name}" for name in active_locks]
        )

    # -- rule 8: blobs but nothing materialised -----------------------------------
    if not commit_dirs and not ref_map:
        return CacheState.ABORTED, ["empty snapshots directory"]

    # -- rule 9: no weights among the resolved files ------------------------------
    if commit_dirs and files is not None:
        has_weight = any(
            getattr(f, "is_weight", False) or _is_weight_name(getattr(f, "rel_path", ""))
            for f in files
        )
        if not has_weight:
            return CacheState.ABORTED, ["no weight files found"]

    # -- rule 10 -------------------------------------------------------------------
    return CacheState.COMPLETE, []


# --------------------------------------------------------------------------- #
# Quantization detection (SP-04 req. 4–8)
# --------------------------------------------------------------------------- #
# The requirement's table order below is the *canonical* output order for
# GGUF labels (req. 7 "canonical order"); regex matching sorts by length.
_GGUF_QUANT_TOKENS: tuple[str, ...] = (
    "IQ1_S", "IQ1_M", "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ2_M",
    "IQ3_XXS", "IQ3_XS", "IQ3_S", "IQ3_M", "IQ4_NL", "IQ4_XS",
    "Q2_K_S", "Q2_K", "Q3_K_S", "Q3_K_M", "Q3_K_L",
    "Q4_0", "Q4_1", "Q4_K_S", "Q4_K_M", "Q5_0", "Q5_1", "Q5_K_S", "Q5_K_M",
    "Q6_K", "Q8_0", "Q8_K", "MXFP4", "TQ1_0", "TQ2_0", "F32", "F16", "BF16", "FP8",
)
_CANONICAL_QUANT = {token.upper(): token for token in _GGUF_QUANT_TOKENS}

#: Req. 4 — ordered alternation, **longest first** (``IQ2_XXS`` before ``IQ2_XS``…)
#: so the longest token wins at any position; case-insensitive on the file's
#: basename without extension.  The boundaries ``(?<![A-Za-z0-9])`` / ``(?![A-Za-z0-9])``
#: stop partial-word hits (``BF16X``, ``Qwen4``) but deliberately allow ``_XL``/
#: ``-UD-`` style decorations around the token: in ``…-UD-Q8_K_XL.gguf`` the
#: canonical label is **Q8_K** (the matched token; suffix text after it is
#: tolerated and dropped — req. 4's documented choice).  Files with several
#: tokens report their leftmost match.
GGUF_QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    + "|".join(sorted(_GGUF_QUANT_TOKENS, key=lambda t: (-len(t), t)))
    + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)

#: Req. 8 — extensions whose files count as model weights.
WEIGHT_EXTENSIONS: tuple[str, ...] = (
    ".safetensors", ".bin", ".gguf", ".pt", ".pth", ".onnx", ".h5", ".msgpack", ".ot",
)

_QUANT_METHOD_LABELS = {
    "awq": "AWQ",
    "gptq": "GPTQ",
    "bitsandbytes": "BNB",
    "fp8": "FP8",
    "compressed-tensors": "COMPRESSED",
    "mxfp4": "MXFP4",
    "exl2": "EXL2",
    "hqq": "HQQ",
}
_DTYPE_LABELS = {"float16": "FP16", "bfloat16": "BF16", "float32": "FP32"}


def _is_weight_name(name: str) -> bool:
    """Req. 8 — extension test, case-insensitive, on the basename."""
    return Path(str(name)).suffix.lower() in WEIGHT_EXTENSIONS


def _transformers_label(data) -> str | None:
    """Req. 6 — one deterministic label from a parsed ``config.json`` dict.

    ``quantization_config.quant_method`` wins (with ``-4bit``/``-8bit`` appended
    when ``bits``/``load_in_4bit``/``load_in_8bit`` say so); otherwise the first
    recognised entry among ``torch_dtype`` / ``dtype``.  Unrecognised input →
    ``None`` (tolerated, never an error).
    """
    if not isinstance(data, dict):
        return None
    qc = data.get("quantization_config")
    if isinstance(qc, Mapping):
        method = str(qc.get("quant_method", "")).strip().lower()
        label = _QUANT_METHOD_LABELS.get(method)
        if label is not None:
            bits = qc.get("bits")
            if bits == 4 or qc.get("load_in_4bit"):
                label += "-4bit"
            elif bits == 8 or qc.get("load_in_8bit"):
                label += "-8bit"
            return label
    for key in ("torch_dtype", "dtype"):
        value = data.get(key)
        if isinstance(value, str):
            mapped = _DTYPE_LABELS.get(value.strip().lower())
            if mapped is not None:
                return mapped
    return None


def _config_json_label(commit_dir: Path) -> str | None:
    """Parse one ``snapshots/<commit>/config.json`` (req. 6 limits); never raises."""
    cfg = commit_dir / "config.json"
    try:
        st = cfg.stat()
        if not os.path.isfile(cfg) or st.st_size > _CONFIG_JSON_MAX_BYTES:
            logger.debug("config.json skipped (>256 KiB or not a file): %s", cfg)
            return None
        data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        logger.debug("config.json unreadable/unparseable — tolerated: %s", cfg)
        return None
    return _transformers_label(data)


def _annotate_quant_fields(files) -> list[FileEntry]:
    """Return fresh :class:`FileEntry` copies with ``is_weight``/``quant`` filled.

    ADL-20: ``FileEntry`` is **frozen** (SP-01 contract), so “filling in” the
    per-file fields means replacing each entry with an annotated copy —
    :func:`scan_model` stores the returned list as ``ModelEntry.files``, which
    is where SP-05 reads quants from.  The public :func:`detect_quants` stays a
    side-effect-free ``(labels, primary)`` computation.
    """
    out: list[FileEntry] = []
    for f in files or ():
        name = f.rel_path or (f.snapshot_path.name if f.snapshot_path is not None else "")
        is_weight = _is_weight_name(name)
        quant = None
        if is_weight:
            match = GGUF_QUANT_RE.search(Path(str(name)).stem)
            if match is not None:
                quant = _CANONICAL_QUANT[match.group(1).upper()]
        out.append(replace(f, is_weight=is_weight, quant=quant))
    return out


def detect_quants(files, model_dir) -> tuple[list[str], str]:
    """Model-level quantization labels + primary label (req. 5–7), side-effect free.

    Deterministic assembly:

    * every weight file is annotated from its extension (:data:`WEIGHT_EXTENSIONS`)
      and, when its stem matches :data:`GGUF_QUANT_RE`, gets the **canonical**
      token — including ``mmproj-*`` files (recorded per-file, req. 5);
    * model-level GGUF labels exclude mmproj tokens whenever at least one
      non-mmproj weight file exists; an mmproj-only model keeps its own label;
    * the transformers side comes from each commit's ``config.json`` (≤256 KiB,
      parse errors tolerated); the first recognised label across alphabetically
      sorted commits wins, appended after the GGUF labels and deduped;
    * weights exist but nothing was recognised → ``(["unknown"], "unknown")``
      (req. 6 — not an error); no weights at all → ``([], "unknown")`` (req. 7);
    * ``primary_quant`` = the quant of the largest weight file (ties broken
      alphabetically by label).

    To also store the annotated per-file entries, call
    :func:`_annotate_quant_fields` first and pass its result here (that is what
    :func:`scan_model` does); passing raw files works too — annotation happens
    internally and only the tuple is returned.
    """
    path = Path(model_dir)
    files = _annotate_quant_fields(files)  # idempotent when already annotated

    weight_files = [f for f in files if f.is_weight]
    if not weight_files:
        return [], "unknown"  # req. 7 — last sentence

    def is_mmproj(f: FileEntry) -> bool:
        base = Path(str(f.rel_path)).name.lower()
        return base.startswith("mmproj")

    others = [f for f in weight_files if not is_mmproj(f)]
    labelled = others if others else weight_files  # req. 5 exclusion

    order = {token: i for i, token in enumerate(_GGUF_QUANT_TOKENS)}
    labels: list[str] = []
    seen: set[str] = set()
    for f in labelled:
        if f.quant and f.quant not in seen:
            seen.add(f.quant)
            labels.append(f.quant)
    labels.sort(key=lambda q: order.get(q, len(order)))  # canonical GGUF order

    t_label: str | None = None
    for commit_dir in _snapshot_commit_dirs(path / "snapshots"):  # sorted commits
        t_label = _config_json_label(commit_dir)
        if t_label is not None:
            break
    if t_label is not None and t_label not in seen:
        labels.append(t_label)  # transformers label goes last (req. 7)

    if not labels:
        return ["unknown"], "unknown"  # req. 6 — weights but no recognised config/tokens

    candidates = [(f.size, f.quant) for f in weight_files if f.quant]
    if candidates:
        primary = min(candidates, key=lambda pair: (-pair[0], pair[1]))[1]
    else:
        primary = t_label or labels[0]
    return labels, primary


# --------------------------------------------------------------------------- #
# Sizes (SP-04 req. 9–12)
# --------------------------------------------------------------------------- #
_OK_STATUSES = frozenset({LinkStatus.REAL, LinkStatus.SYMLINK, LinkStatus.CASCADED})


def compute_sizes(
    files,
    blob_index: Mapping[Path, BlobRef] | None,
) -> tuple[int, int, int]:
    """ ``(size_logical, size_shared, size_exclusive)`` for one model (req. 9).

    Each **distinct** real blob reachable through a snapshot entry counts once
    (deduped by final-target path — several commits or shards may share it).
    A blob whose :class:`~hf_analyst.models.BlobRef` says ``refcount > 1`` adds
    its bytes to ``size_shared``; BROKEN/LOOP/DENIED chains contribute 0.
    Sizes come from the blob index when known, else from ``FileEntry.size``
    (already stat'ed by :func:`resolve_snapshot_entries`) — no extra I/O.
    """
    index = blob_index or {}
    seen: set[str] = set()
    logical = 0
    shared = 0
    for f in files or ():
        chain = f.chain
        if chain is None or chain.status not in _OK_STATUSES or not chain.final_exists:
            continue
        target = chain.final_target
        if target is None:
            continue
        key = str(target)
        if key in seen:
            continue
        seen.add(key)
        ref = index.get(target)
        size = ref.size if ref is not None else f.size
        logical += size
        if ref is not None and ref.refcount > 1:
            shared += size
    return logical, shared, logical - shared


def format_bytes(n: int | float) -> str:
    """Req. 12 — binary-unit humanisation: ``0 B`` for zero, whole bytes below
    1 KiB, one decimal from 1 KiB up through TiB (values ≥1024 TiB stay in TiB).
    """
    if n == 0:
        return "0 B"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    idx = 0
    value = float(n)
    while abs(value) >= 1024.0 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if units[idx] == "B":
        return f"{int(value)} B"
    return f"{value:.1f} {units[idx]}"


# --------------------------------------------------------------------------- #
# scan_cache (SP-04 req. 13, 15)
# --------------------------------------------------------------------------- #
def _collect_locks(model_dir: Path) -> list[Path]:
    """All ``*.lock`` files attributable to one model, sorted + deduped.

    Sources (req. 1's ``locks`` definition): ``<cache_root>/.locks/<dirname>/*.lock``
    — the cache root being the model dir's parent for the standard layout — and
    ``<model_dir>/*.lock`` itself.  Studio bookkeeping files live in the same
    directory but only ``*.lock`` names are collected (rule-7 table).
    """
    found: dict[str, Path] = {}
    try:
        outside = sorted((model_dir.parent / ".locks" / model_dir.name).glob("*.lock"))
    except OSError:  # pragma: no cover - glob is lazy; guard anyway
        outside = []
    for lock in outside:
        found[str(lock)] = lock
    try:
        inside = sorted(model_dir.glob("*.lock"))
    except OSError:
        inside = []
    for lock in inside:
        found.setdefault(str(lock), lock)
    return [found[k] for k in sorted(found)]


def scan_model(
    model_dir: os.PathLike[str] | str,
    mounts: MountTable | None = None,
    blob_index: Mapping[Path, BlobRef] | None = None,
    config: Config | None = None,
) -> ModelEntry:
    """Fill one :class:`~hf_analyst.models.ModelEntry` for a ``models--*`` dir.

    Composes the SP-02…SP-04 pieces: resolved paths + external-symlink detection,
    mount & read-only facts, snapshot/refs inventory, traced files, quant labels
    (req. 5–8), sizes (req. 9), incomplete/lock bookkeeping incl. ``stale_locks``
    (req. 3 — informational only), state classification and storage tier via
    ``config.tier_for(real_path)`` (a missing config means "no hot/cold set"
    → fresh :class:`Config`, so tiers come out ``OTHER``).  ``mounts``/``blob_index``
    default to a freshly read table / an empty index; :func:`scan_cache` passes
    both once for the whole cache.  Logs one INFO line per model and DEBUG per
    file (req. 15).  IO-error-safe like everything in this module.
    """
    path = _abs_path(model_dir)
    try:
        org, name = ModelEntry.from_dirname(path.name)
        entry = ModelEntry(org=org, name=name)
    except ValueError:
        entry = ModelEntry()
        entry.repo_id = path.name  # post_init already ran; safe to override
    entry.path = path
    entry.real_path = _resolve_lenient(path)
    try:
        entry.external_symlink = path.is_symlink() and not _is_within(
            entry.real_path, path.parent
        )
    except OSError:  # pragma: no cover - is_symlink swallows errors itself
        entry.external_symlink = False

    table = mounts if mounts is not None else read_mounts()
    entry.mount = table.for_path(entry.real_path)
    entry.read_only = table.is_read_only(entry.real_path)

    # -- inventory -----------------------------------------------------------
    entry.snapshots = [d.name for d in _snapshot_commit_dirs(path / "snapshots")]
    entry.refs = _read_ref_map(path)
    # ADL-20: FileEntry is frozen → the annotated *copies* become ModelEntry.files.
    files = _annotate_quant_fields(resolve_snapshot_entries(path))
    entry.files = files
    entry.chains = {f.rel_path: f.chain for f in files if f.chain is not None}

    # -- quants ------------------------------------------------------------------
    entry.quantizations, entry.primary_quant = detect_quants(files, path)

    # -- sizes & blob-derived facts ----------------------------------------------
    index: Mapping[Path, BlobRef] = blob_index if blob_index is not None else {}
    logical, shared_bytes, _exclusive = compute_sizes(files, index)
    entry.size_logical = logical
    entry.size_shared = shared_bytes  # size_exclusive is the derived property (ADL-12)

    locks = _collect_locks(path)
    entry.lock_files = [str(p) for p in locks]
    now = time.time()
    # req. 3 — stale = mtime older than 24 h; purely informational (ADL-19).
    entry.stale_locks = [
        str(p)
        for p in locks
        if (_safe_mtime(p) is not None and (now - _safe_mtime(p)) > LOCK_STALE_S)
    ]
    entry.incomplete_files = _find_incomplete_files(path, index, locks)

    # -- state -------------------------------------------------------------------
    entry.state, entry.problems = classify_state(
        path, files=files, chains=None, blobs=index, locks=locks
    )

    cfg = config if config is not None else Config()
    try:
        entry.storage_tier = cfg.tier_for(entry.real_path)
    except Exception:  # pragma: no cover - tier_for never raises on sane input
        entry.storage_tier = StorageTier.UNKNOWN

    try:
        entry.shared_blobs = [p.name for p in shared_blobs_of(entry, dict(index))]
    except (ValueError, OSError):  # pragma: no cover - dirname misuse guard
        entry.shared_blobs = []

    # -- logging (req. 15) ----------------------------------------------------------
    histogram: dict[str, int] = {}
    for f in files:
        key = f.chain.status.value if f.chain is not None else "none"
        histogram[key] = histogram.get(key, 0) + 1
        logger.debug(
            "%s/%s: %s size=%d quant=%s weight=%s",
            entry.repo_id or path.name, f.rel_path,
            f.chain.label if f.chain is not None else "?", f.size, f.quant, f.is_weight,
        )
    logger.info(
        "model %s: state=%s logical=%s (%d B) shared=%s quants=%s primary=%s hops=%s",
        entry.repo_id or path.name, entry.state.value,
        format_bytes(logical), logical, format_bytes(shared_bytes),
        ",".join(entry.quantizations) or "-", entry.primary_quant, histogram,
    )
    return entry


def _safe_mtime(path: Path) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _coerce_root_kind(root_kind) -> RootKind:
    """Enum coercion for the optional ``root_kind`` tagging argument (SP-12)."""
    if root_kind is None:
        return RootKind.HF_CACHE
    if isinstance(root_kind, RootKind):
        return root_kind
    try:
        return RootKind(str(root_kind))
    except (ValueError, TypeError):
        return RootKind.HF_CACHE


def _fill_single_root(
    scan: CacheScan,
    root: Path,
    kind: RootKind,
    rid: str,
    info: CacheRootInfo | None,
) -> None:
    """Tag models/hub blobs and fill the single-entry ``scan.roots`` (SP-12 req. 12)."""
    from .roots import root_id_for  # local import: roots.py imports this module

    effective_id = rid or root_id_for(kind, root)
    for m in scan.models:
        m.root_id = effective_id
        m.root_kind = kind
        m.layout = LayoutKind.HF_HUB
    if scan.hub_blobs:
        scan.hub_blobs = [replace(b, root_id=effective_id) for b in scan.hub_blobs]
    problems = list(info.problems) if info is not None else []
    exists = bool(info.exists) if info is not None else bool(scan.cache_root is not None)
    scan.roots = [
        ModelRoot(
            id=effective_id,
            kind=kind,
            path=root,
            label="",
            source=scan.source,
            enabled=True,
            exists=exists,
            real_path=scan.real_root,
            layout=LayoutKind.HF_HUB,
            read_only=scan.read_only,
            mount=scan.mount,
            model_count=len(scan.models),
            total_unique_bytes=scan.total_unique_bytes,
            total_logical_bytes=scan.total_logical_bytes,
            warnings=list(scan.warnings),
            problems=problems,
        )
    ]


def scan_cache(
    cache_root: os.PathLike[str] | str | None = None,
    config: Config | None = None,
    mounts: MountTable | None = None,
    *,
    root_id: str = "",
    root_kind: RootKind | None = None,
) -> CacheScan:
    """One full, **never-raising** scan of a Hugging Face cache root (req. 13).

    ``cache_root=None`` discovers the root via :func:`discover_cache_root`
    (``source`` records the winning rule); an explicit argument is used as-is
    (``source="argument"``).  Pipeline: probe the root once, build the blob
    index once, then :func:`scan_model` per ``models--*`` dir — one failing model
    degrades to a stub entry + warning instead of losing the whole scan.  On any
    *unexpected* exception an empty :class:`~hf_analyst.models.CacheScan` with a
    traceback summary in ``warnings`` is returned (full traceback goes to the
    log).  Models are sorted by ``repo_id.lower()``; ``total_unique_bytes``
    counts every distinct real blob once (index sizes), ``total_logical_bytes``
    sums per-model logical sizes (shared blobs counted per model — deliberately
    larger).

    SP-12 additive hooks: optional keyword-only ``root_id`` / ``root_kind`` tag
    every model (``root_id``/``root_kind``/``layout=HF_HUB``) and every hub blob
    (``root_id``), and fill a single-entry ``scan.roots``.  Positional calls
    ``scan_cache(root, config, mounts)`` behave exactly as before.
    """
    t0 = time.perf_counter()
    started = datetime.now(timezone.utc)
    kind = _coerce_root_kind(root_kind)
    resolved_root: Path | None = None
    root_info: CacheRootInfo | None = None

    def finish(scan: CacheScan) -> CacheScan:
        scan.scanned_at = started
        scan.duration_s = time.perf_counter() - t0
        if resolved_root is not None:
            _fill_single_root(scan, resolved_root, kind, root_id, root_info)
        return scan

    try:
        scan = CacheScan()
        if cache_root is None:
            root, rule = discover_cache_root(config)
            scan.source = rule
        else:
            root = _abs_path(cache_root)
            scan.source = "argument"
        resolved_root = root
        scan.cache_root = root

        table = mounts if mounts is not None else read_mounts()
        scan.warnings.extend(table.warnings)

        info = probe_cache_root(root, table)
        root_info = info
        scan.real_root = info.real_path
        scan.mount = info.mount
        scan.read_only = info.read_only
        scan.warnings.extend(info.problems)
        if not info.exists:
            logger.info("cache root %s does not exist — empty scan", root)
            return finish(scan)

        index_problems: list[str] = []
        index = build_blob_index(root, problems=index_problems)
        scan.warnings.extend(index_problems)
        scan.hub_blobs = sorted(
            (b for b in index.values() if b.is_hub_blob), key=lambda b: str(b.path)
        )
        scan.total_unique_bytes = sum(b.size for b in index.values())  # req. 10

        try:
            model_dirs = sorted(root.glob(f"{_MODEL_PREFIX}*"), key=str)
        except OSError as exc:  # pragma: no cover - glob swallows most errors
            scan.warnings.append(f"cannot list model dirs under {root}: {exc}")
            model_dirs = []

        for model_dir in model_dirs:
            name = model_dir.name
            try:
                is_dir = model_dir.is_dir()
            except OSError:
                is_dir = False
            if not is_dir:
                scan.warnings.append(f"skipping non-directory entry {name}")
                continue
            try:
                scan.models.append(
                    scan_model(model_dir, mounts=table, blob_index=index, config=config)
                )
            except Exception as exc:  # one bad model must not sink the scan
                logger.exception("model scan failed for %s", name)
                scan.warnings.append(
                    f"model scan failed {name}: {type(exc).__name__}: {exc}"
                )
                try:
                    org, nm = ModelEntry.from_dirname(name)
                    stub = ModelEntry(org=org, name=nm)  # post_init derives repo_id
                except ValueError:
                    stub = ModelEntry()
                    stub.repo_id = name
                stub.path = model_dir
                stub.real_path = _resolve_lenient(model_dir)
                stub.state = CacheState.UNKNOWN
                stub.problems = [f"scan failed: {type(exc).__name__}: {exc}"]
                scan.models.append(stub)

        scan.models.sort(key=lambda m: (m.repo_id or "").lower())  # req. 13
        scan.total_logical_bytes = sum(m.size_logical for m in scan.models)  # req. 11
        logger.info(
            "scan of %s finished: %d models, unique=%s (%d B), logical=%s in %.3f s",
            root, len(scan.models), format_bytes(scan.total_unique_bytes),
            scan.total_unique_bytes, format_bytes(scan.total_logical_bytes),
            time.perf_counter() - t0,
        )
        return finish(scan)
    except Exception as exc:  # req. 13 — never raise; empty scan + traceback summary
        logger.exception("unexpected error during cache scan")
        return CacheScan(
            scanned_at=started,
            duration_s=time.perf_counter() - t0,
            warnings=[f"scan aborted by unexpected error: {type(exc).__name__}: {exc}"],
        )