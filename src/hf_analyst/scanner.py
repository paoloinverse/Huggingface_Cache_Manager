"""Cache discovery & environment detection (SP-02, milestone M1).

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
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

# MountInfo's canonical home is models.py (SP-01 shared contract); SP-02 owns
# the mount *table* around it and re-exports the type for convenience.
from .models import MountInfo

if TYPE_CHECKING:  # pragma: no cover - typing only, no runtime dependency
    from .config import Config

__all__ = [
    "MountInfo",  # re-export (see note above)
    "MountTable",
    "CacheRootInfo",
    "read_mounts",
    "find_mount",
    "discover_cache_root",
    "is_cross_device",
    "probe_cache_root",
]

DEFAULT_PROC_MOUNTS = "/proc/mounts"
_MODEL_PREFIX = "models--"
_OCTAL_RE = re.compile(r"\\([0-7]{3})")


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
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as fh:
            raw_lines = fh.readlines()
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


# --- SP-03: symlink tracer & shared-blob index (trace_chain, build_blob_index) — next subplan ---
