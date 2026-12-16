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

import os
import re
import stat as _stat_mod
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

# The record types' canonical home is models.py (SP-01 shared contract); this
# module owns the *functions* that produce them and re-exports the ones its
# public API returns.
from .models import (
    BlobRef,
    FileEntry,
    LinkStatus,
    MountInfo,
    SymlinkChain,
    SymlinkHop,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, no runtime dependency
    from .config import Config
    from .models import ModelEntry

__all__ = [
    # types (canonical home: models.py)
    "MountInfo",
    "BlobRef",
    "FileEntry",
    "LinkStatus",
    "SymlinkChain",
    "SymlinkHop",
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
]

DEFAULT_PROC_MOUNTS = "/proc/mounts"
_MODEL_PREFIX = "models--"
_OCTAL_RE = re.compile(r"\\([0-7]{3})")
MAX_HOPS = 40
"""Hard cap on links followed by :func:`trace_chain` (real HF chains are ≤ 3)."""

_SIDE_CAR_SUFFIXES = (".refs", ".lock")   # bookkeeping files — never blobs (req. 7)
_INCOMPLETE_SUFFIX = ".incomplete"        # blob-but-invalid; flagged, size-excluded later
_SHARED_BLOB_MARKER = ".huggingface-shared-blobs"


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


# --- SP-04: state classifier, quant parser & size accounting — next subplan ---
