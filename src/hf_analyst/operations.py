"""Filesystem operations for HF Cache Analyst — SP-08 "Move" section.

The most dangerous code in the project: relocating a model out of the HF cache
without losing data and without leaving broken links.  Two styles:

* **SYMLINK** (Move & Symlink) — materialize a self-contained, *flattened*
  HF model directory at ``<dest_root>/<org>/<name>`` (real blobs, clean
  1-hop relative snapshot links, cascades gone), then atomically swap the
  cache entry for a single directory symlink.  Hugging Face keeps working
  through the link with zero env-var hacks (master plan §4.4).
* **PRUNE** (Prune & Move) — same destination materialization, but the cache
  entry is *removed*: exclusive hub-store blobs are deleted and shared ones
  keep serving the remaining models (``.refs`` sidecar rewritten atomically).

Design rules (subplans/SP-08 + index conventions):

* pure stdlib — this module must import **headless** (no Qt); the only
  ``Cancelled`` it raises is :class:`hf_analyst.models.Cancelled`, which is
  exactly what ``workers.OperationWorker`` maps to its ``cancelled()`` signal
  (ADL-32).
* preflight (:func:`plan_move` / :func:`preflight_move`) never mutates; every
  refusal is a :class:`MoveBlocked` carrying one of the ten contract codes.
* execute (:func:`execute_move`) is journal-guarded and rolls back on any
  failure before the commit point, so an interrupted move leaves either the
  untouched source or a verifiable destination — never a half-swapped cache.
* shared blobs are only ever *kept*: a hub blob is deleted solely when the
  freshly rebuilt index says this model was its **only** referrer; anything
  ambiguous stays (a leak is safe, a deletion is not).
* destination filesystems without POSIX symlinks (NTFS family) get their
  snapshot entries materialized as real copies instead — see :data:`NO_SYMLINK_FSTYPES`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import stat as _stat_mod
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from .models import Cancelled, ModelEntry, MoveStyle
from .scanner import (
    build_blob_index,
    format_bytes,
    read_mounts,
    trace_chain,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the module headless
    from .models import CacheScan
    from .scanner import MountTable
    from .workers import CancelToken, ProgressReporter

__all__ = [
    "Cancelled",
    "MoveBlocked",
    "MoveVerificationError",
    "MoveFailed",
    "PlannedFile",
    "MovePlan",
    "MoveResult",
    "MoveBatchResult",
    "build_destination_dir",
    "plan_move",
    "preflight_move",
    "execute_move",
    "verify_tree",
    "write_journal",
    "read_journal",
    "remove_journal",
    "recover_journal",
    "CHUNK_SIZE",
    "FREE_SPACE_MARGIN",
    "JOURNAL_NAME",
    "MOVE_BLOCK_CODES",
    "NO_SYMLINK_FSTYPES",
]

logger = logging.getLogger("hf_analyst.operations")

# --------------------------------------------------------------------------- #
# constants (SP-08 reqs. 6, 10)
# --------------------------------------------------------------------------- #
#: req. 10b — blob copies stream in this chunk size.
CHUNK_SIZE = 8 * 1024 * 1024
#: req. 6 — free-space margin: ``free >= ceil(total * 1.05)`` for both styles.
FREE_SPACE_MARGIN = 1.05
#: crash-recovery marker written into the destination while a move runs (reqs. 2, 12).
JOURNAL_NAME = ".hf-move-journal.json"
_JOURNAL_VERSION = 1
_STATE_COPYING = "copying"
#: naming of the temporary artifacts used by the atomic swap / recovery (reqs. 10f, 12)
_OLD_SUFFIX = ".hfmove-old-"
_NEW_SUFFIX = ".hfmove-new"
_PART_SUFFIX = ".part"
#: bookkeeping suffixes that are never model payloads (mirrors SP-03 req. 7)
_SIDE_CAR_SUFFIXES = (".refs", ".lock")
#: destination filesystems that cannot host POSIX symlinks — snapshot entries
#: are materialized as real copies there instead (SP-08 risk note; ADL-34).
NO_SYMLINK_FSTYPES = frozenset(
    {"ntfs", "vfat", "exfat", "fuseblk", "cifs", "smbfs", "9p"}
)
#: req. 5 — the exhaustive set of refusal codes.
MOVE_BLOCK_CODES = (
    "read_only_source",
    "dest_not_writable",
    "dest_not_a_directory",
    "dest_inside_source",
    "source_missing",
    "dest_exists",
    "insufficient_space",
    "no_files",
    "same_path",
    "unsupported",
)
_DEFAULT_BLOCK_REASONS = {
    "read_only_source": "the source model sits on a read-only mount — move disabled",
    "dest_not_writable": "destination (or its nearest existing ancestor) is not writable",
    "dest_not_a_directory": "a destination path component exists but is not a directory",
    "dest_inside_source": "destination lies inside the source model directory",
    "source_missing": "the source model directory does not exist",
    "dest_exists": "destination already exists",
    "insufficient_space": "not enough free space on the destination filesystem",
    "no_files": "the model has no file content to move",
    "same_path": "destination resolves to the same location as the source",
    "unsupported": "unsupported arrangement or identifier",
}

# --------------------------------------------------------------------------- #
# exceptions
# --------------------------------------------------------------------------- #
class MoveBlocked(Exception):
    """Preflight refused a move; ``code`` is one of :data:`MOVE_BLOCK_CODES`.

    Constructible both ways the spec uses: ``MoveBlocked(reason, code)`` with
    an explicit human reason (req. 5) and the acceptance form
    ``MoveBlocked("insufficient_space")`` — a single known-code argument sets
    :attr:`code` and fills :attr:`reason` with the default text for it.
    """

    def __init__(self, reason_or_code: str = "", code: str = "") -> None:
        if not code and reason_or_code in MOVE_BLOCK_CODES:
            self.code = reason_or_code
            self.reason = _DEFAULT_BLOCK_REASONS.get(self.code, self.code)
        else:
            self.code = code or ""
            self.reason = reason_or_code or (
                _DEFAULT_BLOCK_REASONS.get(self.code, "") if self.code else ""
            )
        text = f"{self.code}: {self.reason}" if self.code and self.reason else (
            self.reason or self.code or "move blocked"
        )
        super().__init__(text)

    def __str__(self) -> str:  # keep the full code+reason visible in tracebacks
        return super().__str__()


class MoveVerificationError(Exception):
    """Post-copy verification failed (req. 10e); carries every problem found."""

    def __init__(self, problems: list[str] | None = None) -> None:
        self.problems = list(problems or [])
        shown = "; ".join(self.problems[:5])
        more = f" (+{len(self.problems) - 5} more)" if len(self.problems) > 5 else ""
        super().__init__(f"verification failed: {shown}{more}")


class MoveFailed(Exception):
    """A move was aborted; :attr:`rolled_back` says whether the source is untouched.

    ``True`` — the failure happened before (or during an undone) commit:
    partial destinations were removed and the cache entry still holds the
    original data.  ``False`` — the commit point was passed and undoing is not
    possible; the message says where the data survived (usually the verified
    destination).
    """

    def __init__(self, cause: BaseException | str, rolled_back: bool = False) -> None:
        self.cause = cause if isinstance(cause, BaseException) else RuntimeError(str(cause))
        self.rolled_back = bool(rolled_back)
        name = type(self.cause).__name__
        suffix = (
            " — rolled back, source untouched"
            if self.rolled_back
            else " — NOT rolled back; see warnings/dest for where the data survived"
        )
        super().__init__(f"{name}: {self.cause}{suffix}")


# --------------------------------------------------------------------------- #
# plan records (reqs. 3, 10)
# --------------------------------------------------------------------------- #
@dataclass
class PlannedFile:
    """One source→destination file operation inside a :class:`MovePlan`.

    ``kind``: ``blob``/``ref``/``tree``/``meta`` are real-file copies; ``link``
    is a *new* snapshot symlink whose relative text lives in ``link_target``
    (``None`` means "plain file at ``dst``" — used for materialized entries on
    symlink-less filesystems and real files found inside ``snapshots/``).
    ``sha_kind`` enables opt-in hash verification from the blob filename.
    """

    src: Path
    dst: Path
    size: int = 0
    kind: Literal["blob", "ref", "tree", "meta", "link"] = "blob"
    sha_kind: Literal["sha256", "sha1", "none"] = "none"
    link_target: str | None = None   # appended after the contract fields (positional-safe)


@dataclass
class MovePlan:
    """A fully checked, mutation-free move plan (reqs. 3–9).

    Field order of the first ten entries is pinned by the subplan contract;
    later additions carry defaults so positional construction stays safe.
    ``shared_blobs_kept`` lists hub-store blobs PRUNE must NOT delete because
    other models reference them (req. 9 — advisory only: :func:`execute_move`
    re-derives deletion decisions from a *fresh* index at commit time, which is
    what makes sequential multi-model batches safe).
    """

    repo_id: str = ""
    style: MoveStyle = MoveStyle.SYMLINK
    src_model_dir: Path | None = None
    dest_model_dir: Path | None = None
    files: list[PlannedFile] = field(default_factory=list)
    total_bytes: int = 0
    free_bytes: int = 0
    is_repoint: bool = False
    target_existing: bool = False
    warnings: list[str] = field(default_factory=list)
    # -- SP-08 additions (appended with defaults) -----------------------------
    cache_root: Path | None = None
    shared_blobs_kept: list[Path] = field(default_factory=list)

    @property
    def copy_files(self) -> list[PlannedFile]:
        """Entries that copy real bytes (everything except symlinks)."""
        return [f for f in self.files if not (f.kind == "link" and f.link_target)]


@dataclass
class MoveResult:
    """Outcome of one committed :func:`execute_move` (req. 10)."""

    moved_bytes: int = 0
    files_copied: int = 0
    duration_s: float = 0.0
    warnings: list[str] = field(default_factory=list)
    dest_model_dir: Path | None = None
    style: MoveStyle | None = None


@dataclass
class MoveBatchResult:
    """Aggregate of a sequential multi-model move (UI status line, req. 16)."""

    models_moved: int = 0
    moved_bytes: int = 0
    duration_s: float = 0.0
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# small path helpers (headless; mirrors the scanner's never-raise philosophy)
# --------------------------------------------------------------------------- #
def _abs_path(value: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(value))))


def _lexists(path: Path) -> bool:
    """Entry exists *without* following a final symlink (``os.lstat``)."""
    try:
        os.lstat(path)
        return True
    except OSError:
        return False


def _is_within(child: Path, parent: Path) -> bool:
    """Component-wise containment (component-wise, ``/home/a`` not within ``/home/ab``)."""
    try:
        return child == parent or parent in child.parents
    except TypeError:  # pragma: no cover - defensive
        return False


def _realpath(path: Path) -> Path:
    """``resolve(strict=False)``, degrading to ``abspath`` on loops (never raises)."""
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.abspath(str(path)))


def _nearest_existing(path: Path) -> Path:
    """The nearest existing ancestor of ``path`` (inclusive), for space/writability probes."""
    current = path
    while not _lexists(current):
        if current.parent == current:
            return path  # nothing exists — let the caller deal with it
        current = current.parent
    return current


def _dir_is_empty(path: Path) -> bool:
    """True when ``path`` is a readable directory without entries; unreadable ⇒ False (safe)."""
    try:
        with os.scandir(path) as it:
            return next(it, None) is None
    except OSError:
        return False


def _sha_kind(name: str) -> Literal["sha256", "sha1", "none"]:
    """Digest algorithm implied by a blob filename (req. 10e)."""
    lowered = name.lower()
    if len(lowered) == 64 and all(c in "0123456789abcdef" for c in lowered):
        return "sha256"
    if len(lowered) == 40 and all(c in "0123456789abcdef" for c in lowered):
        return "sha1"
    return "none"


def _rmtree_no_follow(path: Path) -> None:
    """Delete ``path`` never following symlinks (req. 14); missing entry is a no-op."""
    if not _lexists(path):
        return
    if path.is_symlink() or not path.is_dir():
        os.unlink(path)
    else:
        shutil.rmtree(path)   # rmtree itself never follows symlinked dirs/links


def _safe_unlink(path: Path) -> bool:
    """``os.unlink`` tolerating a missing entry; returns whether something was removed."""
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:  # pragma: no cover - environment dependent
        logger.debug("could not unlink %s: %s", path, exc)
        return False


def _iter_files(root: Path) -> list[tuple[Path, str]]:
    """Every non-directory entry under ``root`` as ``(path, rel_path)`` (sorted per level).

    Same semantics as the scanner's snapshot walk: symlinked *directories* are
    entries (never descended into), hidden files included; unreadable dirs are
    skipped silently.
    """
    out: list[tuple[Path, str]] = []
    stack: list[tuple[Path, str]] = [(root, "")]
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
    return sorted(out, key=lambda t: t[1])


def _digest_of(path: Path, algo: Literal["sha256", "sha1"]) -> str | None:
    """Hex digest of a file's content (streamed); ``None`` on read errors."""
    try:
        h = hashlib.sha256() if algo == "sha256" else hashlib.sha1()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(CHUNK_SIZE)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError as exc:  # pragma: no cover - verification path re-checks existence first
        logger.debug("hashing %s failed: %s", path, exc)
        return None


# --------------------------------------------------------------------------- #
# destination layout (req. 1)
# --------------------------------------------------------------------------- #
def build_destination_dir(dest_root: str | os.PathLike[str], repo_id: str) -> Path:
    """``<dest_root>/<org>/<name>`` for a ``repo_id`` — traversal-safe.

    Rejects empty/absolute parts and any ``..`` component with
    ``MoveBlocked(code="unsupported")`` (req. 1).  The returned path is
    absolute + user-expanded but NOT resolved, so it can be compared against
    unresolved source paths; use :func:`_realpath` for containment checks.
    """
    root = _abs_path(dest_root)
    text = str(repo_id or "")
    org, sep, name = text.partition("/")
    if not sep:
        raise MoveBlocked(f"repo_id must be '<org>/<name>': {repo_id!r}", "unsupported")
    for label, part in (("org", org), ("name", name)):
        if not part or Path(part).is_absolute():
            raise MoveBlocked(
                f"invalid repo_id {repo_id!r}: empty or absolute {label} part", "unsupported"
            )
        if ".." in Path(part).parts:
            raise MoveBlocked(f"invalid repo_id {repo_id!r}: '..' component in {label}", "unsupported")
    return root / org / name


# --------------------------------------------------------------------------- #
# preflight (reqs. 4–9) — pure: never mutates anything, not even directories
# --------------------------------------------------------------------------- #
def plan_move(
    model: ModelEntry,
    dest_root: str | os.PathLike[str] | None,
    style: MoveStyle | str,
    scan: "CacheScan | None" = None,
    config: Any = None,
    *,
    overwrite: bool = False,
    mounts: "MountTable | None" = None,
) -> MovePlan:
    """Build the complete :class:`MovePlan` for one model, refusing anything unsafe.

    Contract signature is ``(model, dest_root, style, scan, config)``; ``config``
    is accepted for contract symmetry (nothing in the plan depends on it yet).
    ``overwrite=True`` allows an existing non-empty destination (not exposed in
    the UI, req. 4).  ``mounts`` injects a fake/real :class:`~hf_analyst.scanner.MountTable`
    for tests; the default reads ``/proc/mounts`` once.

    Raises :class:`MoveBlocked` with one of the ten contract codes (req. 5).
    """
    if not isinstance(style, MoveStyle):
        try:
            style = MoveStyle(str(style).strip().lower())
        except ValueError as exc:
            raise MoveBlocked(f"unknown move style: {style!r}", "unsupported") from exc

    repo_id = (model.repo_id or "").strip()
    if not repo_id:
        raise MoveBlocked("model carries no repo_id — cannot derive a destination", "unsupported")
    if dest_root is None or not str(dest_root).strip():
        raise MoveBlocked(f"no destination given for {repo_id}", "unsupported")

    dest_root_p = _abs_path(dest_root)
    dest_model_dir = build_destination_dir(dest_root_p, repo_id)   # may raise 'unsupported'

    # -- source resolution ----------------------------------------------------#
    cache_root: Path | None = None
    if scan is not None and getattr(scan, "cache_root", None) is not None:
        cache_root = _abs_path(scan.cache_root)
    src: Path | None = None
    if model.path is not None:
        src = _abs_path(model.path)
    elif cache_root is not None:
        try:
            src = cache_root / model.dirname
        except ValueError:
            src = None
    if src is None or not _lexists(src):
        raise MoveBlocked(
            f"source model directory does not exist: {src if src is not None else '(unknown)'}",
            "source_missing",
        )

    table = mounts if mounts is not None else read_mounts()

    # -- req. 15: read-only source mount ---------------------------------------#
    if table.is_read_only(src):
        raise MoveBlocked(f"source model is on a read-only mount: {src}", "read_only_source")

    # -- destination path sanity ------------------------------------------------#
    # The nearest existing ancestor of the destination must be a directory; that
    # single check subsumes "dest_root exists but is a file" and any intermediate
    # component clash (a child can only exist inside real directories).
    probe = _nearest_existing(dest_model_dir)
    if _lexists(probe) and not probe.is_dir():
        raise MoveBlocked(
            f"destination path component exists but is not a directory: {probe}",
            "dest_not_a_directory",
        )

    # -- identity & containment (reqs. 4, 5) ------------------------------------#
    src_real = _realpath(src)
    if _realpath(dest_model_dir) == src_real:
        # checked FIRST (identity is not containment): covers the re-point no-op
        # case — the model is already symlinked exactly where it would go (req. 4).
        raise MoveBlocked(
            f"destination resolves to the same location as the source: {dest_model_dir}", "same_path"
        )
    if _is_within(_abs_path(dest_model_dir), src_real) or (
        _lexists(dest_root_p) and _is_within(_realpath(dest_root_p), src_real)
    ):
        raise MoveBlocked(
            f"destination {dest_model_dir} lies inside the source model directory", "dest_inside_source"
        )

    # req. 4: an existing destination blocks only when it holds content — an empty
    # directory is a valid (pre-created) landing zone; symlinks always block.
    target_existing = _lexists(dest_model_dir)
    if target_existing and not overwrite:
        allowed_empty = (
            not dest_model_dir.is_symlink() and dest_model_dir.is_dir()
            and _dir_is_empty(dest_model_dir)
        )
        if not allowed_empty:
            raise MoveBlocked(f"destination already exists: {dest_model_dir}", "dest_exists")

    # -- req. 7/15: destination writability (nearest existing ancestor) ---------#
    writable_probe = dest_root_p if _lexists(dest_root_p) else _nearest_existing(dest_model_dir)
    for p in (writable_probe, *([dest_model_dir] if target_existing else [])):
        if table.is_read_only(p) or not os.access(p, os.W_OK | os.X_OK):
            raise MoveBlocked(
                f"destination is not writable: {p} (mount "
                f"{getattr(table.for_path(p), 'label', None) or 'unknown'})", "dest_not_writable"
            )

    # -- enumerate the work ------------------------------------------------------#
    warnings: list[str] = []
    is_repoint = src.is_symlink()   # live truth beats a possibly stale scan flag (req. 4)
    if is_repoint:
        files, total_bytes = _plan_repoint(src, dest_model_dir, table, warnings)
    else:
        files, total_bytes = _plan_content(src, dest_model_dir, table, warnings)

    plan = MovePlan(
        repo_id=repo_id,
        style=style,
        src_model_dir=src,
        dest_model_dir=dest_model_dir,
        files=files,
        total_bytes=total_bytes,
        is_repoint=is_repoint,
        target_existing=target_existing,
        warnings=warnings,
        cache_root=cache_root if cache_root is not None else src.parent,
    )

    # -- reqs. 8/9 content gates --------------------------------------------------#
    if not is_repoint and not any(
        f.kind in ("blob", "link", "meta") for f in plan.files
    ):
        raise MoveBlocked(f"model {repo_id} has no snapshot/blob content to move", "no_files")

    # -- req. 6: free-space margin (1.05×) ----------------------------------------#
    usage_root = dest_root_p if _lexists(dest_root_p) else _nearest_existing(dest_model_dir)
    try:
        plan.free_bytes = shutil.disk_usage(usage_root).free
    except OSError as exc:
        raise MoveBlocked(
            f"cannot read free space on destination filesystem: {exc}", "dest_not_writable"
        ) from exc
    gate_applies = True
    if is_repoint:
        # same-FS re-point only renames directories — no data bytes move (req. 6 scope)
        try:
            gate_applies = os.stat(_realpath(src)).st_dev != os.stat(usage_root).st_dev
        except OSError:
            gate_applies = True   # when in doubt, keep the conservative gate
    if gate_applies:
        required = math.ceil(plan.total_bytes * FREE_SPACE_MARGIN)
        if plan.free_bytes < required:
            raise MoveBlocked(
                f"insufficient space on destination: need {format_bytes(required)} "
                f"(5% margin), free is {format_bytes(plan.free_bytes)}", "insufficient_space"
            )

    # -- req. 9: advisory keep-list for PRUNE (commit re-derives this fresh) -------#
    if style is MoveStyle.PRUNE and not is_repoint and scan is not None:
        hub_by_path = {str(getattr(b, "path", "")): b for b in (getattr(scan, "hub_blobs", None) or [])}
        kept: list[Path] = []
        for f in plan.files:
            if f.kind != "blob":
                continue
            blob_name = f.dst.name
            match = next(
                (b for k, b in hub_by_path.items() if Path(k).name == blob_name), None
            )
            if match is not None and getattr(match, "refcount", 0) > 1:
                kept.append(Path(match.path))
        plan.shared_blobs_kept = sorted(set(kept), key=str)

    logger.info(
        "plan %s → %s (%s): %d files, %s to copy%s",
        repo_id, dest_model_dir, style.value, len(plan.files), format_bytes(total_bytes),
        " [re-point]" if is_repoint else "",
    )
    return plan


def preflight_move(
    model: ModelEntry,
    dest_root: str | os.PathLike[str] | None,
    style: MoveStyle | str,
    scan: "CacheScan | None" = None,
    config: Any = None,
    *,
    overwrite: bool = False,
    mounts: "MountTable | None" = None,
) -> MovePlan:
    """Contract-named alias of :func:`plan_move` (index: ``preflight_move(...)``).

    Preflight is *pure*: it plans and validates but creates no directories and
    copies nothing — :func:`execute_move` does the mutation (req. 7).
    """
    return plan_move(model, dest_root, style, scan, config,
                     overwrite=overwrite, mounts=mounts)


# --------------------------------------------------------------------------- #
# content enumeration for preflight (reqs. 2, 4, 8)
# --------------------------------------------------------------------------- #
_KNOWN_TOP_DIRS = frozenset({"blobs", "refs", "snapshots", "trees"})


def _plan_content(
    src: Path,
    dest_model_dir: Path,
    table: "MountTable",
    warnings: list[str],
) -> tuple[list[PlannedFile], int]:
    """Enumerate every source→destination operation for a normal (non-re-point) move.

    Flattening rules (req. 2): blob entries are copied as *real* files under
    ``<dest>/blobs/<name>`` — resolved content, so shared-blob cascades become
    single local hops — and every healthy snapshot entry becomes a fresh
    relative symlink to that local blob at the correct ``../`` depth (computed
    by :func:`os.path.relpath` from the entry's own parent).  Entries whose
    chain is broken or not backed by the model's ``blobs/`` are skipped with a
    warning — the destination never grows a dangling link.  On filesystems in
    :data:`NO_SYMLINK_FSTYPES` snapshot entries materialize as real copies and
    ``blobs/`` is omitted entirely (no storage doubling; ADL-34).
    """
    blobs_dir = src / "blobs"
    files_blob: list[PlannedFile] = []
    files_ref: list[PlannedFile] = []
    files_tree: list[PlannedFile] = []
    files_meta: list[PlannedFile] = []
    files_link: list[PlannedFile] = []
    total = 0

    mount_info = table.for_path(dest_model_dir)
    fstype = (mount_info.fstype or "").lower() if mount_info is not None else ""
    materialize = fstype in NO_SYMLINK_FSTYPES
    if materialize:
        warnings.append(
            f"destination filesystem '{fstype}' cannot store symlinks — snapshot entries "
            "are materialized as real copies and blobs/ is omitted (no cascades remain)"
        )

    # -- 1. blobs: one real-file copy per distinct entry name ------------------#
    blob_dst_by_name: dict[str, Path] = {}
    if not materialize:
        try:
            entries = sorted(os.scandir(blobs_dir), key=lambda e: e.name)
        except OSError as exc:
            entries = []
            if _lexists(blobs_dir):
                warnings.append(f"cannot list blobs/: {exc}")
        for entry in entries:
            name = entry.name
            if (
                name.endswith(_SIDE_CAR_SUFFIXES)
                or name == JOURNAL_NAME
                or name.endswith(_PART_SUFFIX)
            ):
                continue  # bookkeeping / crash artefacts are never payloads (req. 7 spirit)
            p = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                warnings.append(f"unexpected directory in blobs/ skipped: {name}")
                continue
            chain = trace_chain(p)   # resolves shared-blob symlinks; loop-safe (SP-03)
            if not chain.final_exists or chain.final_target is None:
                warnings.append(
                    f"broken blob symlink skipped: blobs/{name} -> {chain.final_target or '?'}"
                )
                continue
            real = chain.final_target
            try:
                size = os.stat(real).st_size
            except OSError:
                size = 0
            dst = dest_model_dir / "blobs" / name
            files_blob.append(
                PlannedFile(src=p, dst=dst, size=size, kind="blob", sha_kind=_sha_kind(name))
            )
            blob_dst_by_name[name] = dst
            total += size

    # -- 2. snapshot entries: links (or materialized copies on odd filesystems) -#
    snaps_root = src / "snapshots"
    commit_names: set[str] = set()
    has_snaps_root = _lexists(snaps_root)
    if has_snaps_root:
        try:
            top = sorted(os.scandir(snaps_root), key=lambda e: e.name)
        except OSError as exc:
            warnings.append(f"cannot list snapshots/: {exc}")
            top = []
        for entry in top:
            if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
                commit_names.add(entry.name)
    for p, rel in _iter_files(snaps_root) if has_snaps_root else []:
        dst = dest_model_dir / "snapshots" / rel
        chain = trace_chain(p)
        if chain.hops and chain.final_target is not None and _lexists(chain.final_target):
            if chain.final_target.is_dir():
                warnings.append(f"snapshot entry skipped (symlinked directory): snapshots/{rel}")
                continue
        elif not chain.hops:
            # a real file directly inside the snapshot tree — copy it verbatim
            try:
                size = os.stat(p).st_size
            except OSError:
                size = 0
            files_meta.append(PlannedFile(src=p, dst=dst, size=size, kind="meta", sha_kind="none"))
            total += size
            continue
        else:
            warnings.append(f"snapshot entry skipped (broken link): snapshots/{rel}")
            continue

        if materialize or not chain.hops:
            # NTFS-family: copy the resolved real content into the snapshot path itself.
            content = p if not chain.hops else chain.final_target
            try:
                size = os.stat(content).st_size if content is not None else 0
            except OSError:
                size = 0
            files_meta.append(
                PlannedFile(src=content, dst=dst, size=size, kind="meta", sha_kind="none")
            )
            total += size
            continue

        # link mode: map the first hop to this model's planned blob (if any)
        h0 = chain.hops[0].resolved if chain.hops else None
        mapped_name = (
            h0.name
            if h0 is not None and _is_within(h0, blobs_dir) and h0.name in blob_dst_by_name
            else None
        )
        if mapped_name is None:
            warnings.append(
                f"snapshot entry not backed by the model's blobs/ — not recreated: snapshots/{rel}"
            )
            continue
        files_link.append(
            PlannedFile(
                src=p,
                dst=dst,
                size=0,   # req. 8: snapshot links cost zero bytes to move
                kind="link",
                sha_kind="none",
                link_target=os.path.relpath(blob_dst_by_name[mapped_name], dst.parent),
            )
        )

    # -- 3. refs (verbatim) + commit-presence warnings (req. 2 last bullet) ----#
    refs_dir = src / "refs"
    if _lexists(refs_dir):
        for p, rel in _iter_files(refs_dir):
            dst = dest_model_dir / "refs" / rel
            try:
                size = os.stat(p).st_size
            except OSError:
                size = 0
            files_ref.append(PlannedFile(src=p, dst=dst, size=size, kind="ref", sha_kind="none"))
            total += size
            if has_snaps_root and commit_names:
                try:
                    value = p.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if value and value not in commit_names:
                    warnings.append(
                        f"ref '{rel}' points at commit {value[:12]} which has no snapshot directory"
                    )

    # -- 4. trees/ + .transport.* (verbatim) ------------------------------------#
    trees_dir = src / "trees"
    if _lexists(trees_dir):
        for p, rel in _iter_files(trees_dir):
            dst = dest_model_dir / "trees" / rel
            try:
                size = os.stat(p).st_size
            except OSError:
                size = 0
            files_tree.append(PlannedFile(src=p, dst=dst, size=size, kind="tree", sha_kind="none"))
            total += size
    try:
        top_entries = sorted(os.scandir(src), key=lambda e: e.name)
    except OSError as exc:
        warnings.append(f"cannot list model dir {src}: {exc}")
        top_entries = []
    for entry in top_entries:
        name = entry.name
        if name in _KNOWN_TOP_DIRS:
            continue
        p = Path(entry.path)
        if entry.is_dir(follow_symlinks=False):
            warnings.append(f"unrecognised directory not moved: {name}/")
            continue
        if name.startswith(".transport.") and entry.is_file(follow_symlinks=False):
            try:
                size = os.stat(p).st_size
            except OSError:
                size = 0
            files_meta.append(
                PlannedFile(src=p, dst=dest_model_dir / name, size=size, kind="meta", sha_kind="none")
            )
            total += size
        elif name.endswith(_SIDE_CAR_SUFFIXES) or name == JOURNAL_NAME:
            continue  # cache bookkeeping artefacts never travel (req. 7 spirit)
        else:
            warnings.append(f"unrecognised entry not moved: {name}")

    # copy phase order follows req. 10 b→d: real files first, symlinks last.
    files = files_blob + files_ref + files_tree + files_meta + files_link
    return files, total


def _plan_repoint(
    src_link: Path,
    dest_model_dir: Path,
    table: "MountTable",
    warnings: list[str],
) -> tuple[list[PlannedFile], int]:
    """Re-point plan (req. 4): the source is a symlink — no per-file copies.

    ``total_bytes`` is an *estimate* of the target tree's regular-file bytes,
    used only for the cross-FS free-space gate; :func:`execute_move` re-walks
    the tree at run time.  Raises ``MoveBlocked(code="source_missing")`` when
    the current symlink target has vanished.
    """
    files: list[PlannedFile] = []   # a re-point moves directories, not planned files
    target = _realpath(src_link)
    if not target.is_dir():
        raise MoveBlocked(f"current symlink target is missing: {target}", "source_missing")
    total = 0
    abs_links = 0
    for p, _rel in _iter_files(target):
        try:
            st = os.lstat(p)
        except OSError:
            continue
        total += st.st_size
        if _stat_mod.S_ISLNK(st.st_mode) and abs_links < 20:
            try:
                if os.path.isabs(os.readlink(p)):
                    abs_links += 1
            except OSError:
                pass
    if abs_links:
        warnings.append(
            f"re-point target contains {abs_links} absolute symlink(s); they may break after the move"
        )
    return files, total


# --------------------------------------------------------------------------- #
# verification (req. 10e)
# --------------------------------------------------------------------------- #
def verify_tree(plan: MovePlan, mode: Literal["size", "hash"] = "size") -> list[str]:
    """Check every planned destination entry; return a list of problems (empty = OK).

    ``mode="size"`` (default): existence + exact byte size for real files;
    symlinks must carry the planned relative text and resolve through exactly
    one hop to an existing file.  ``mode="hash"`` additionally digests every
    blob whose filename is a valid hex digest of the matching length (req. 10e:
    64-hex ⇒ sha256, 40-hex ⇒ sha1) and compares against that name.
    """
    if mode not in ("size", "hash"):
        raise ValueError(f"verify mode must be 'size' or 'hash', got {mode!r}")
    problems: list[str] = []
    for f in plan.files:
        dst = Path(f.dst)
        if not _lexists(dst):
            problems.append(f"missing after copy: {dst}")
            continue
        if f.kind == "link" and f.link_target is not None:
            try:
                raw = os.readlink(dst)
            except OSError as exc:
                problems.append(f"cannot read link {dst}: {exc}")
                continue
            if raw != f.link_target:
                problems.append(
                    f"symlink target mismatch at {dst}: expected {f.link_target!r}, found {raw!r}"
                )
                continue
            chain = trace_chain(dst)   # SP-03 tracer, reused: must be exactly 1 hop
            if chain.hop_count != 1 or not chain.final_exists:
                problems.append(
                    f"link does not resolve to a real file in one hop: {dst} -> {raw}"
                )
            continue
        # real-file entries (blob/ref/tree/meta, incl. materialized snapshot copies)
        try:
            st = os.lstat(dst)
        except OSError as exc:
            problems.append(f"cannot stat destination {dst}: {exc}")
            continue
        if _stat_mod.S_ISLNK(st.st_mode):
            problems.append(f"expected a real file at the destination, found symlink: {dst}")
            continue
        if not _stat_mod.S_ISREG(st.st_mode):
            problems.append(f"not a regular file: {dst}")
            continue
        if st.st_size != f.size:
            problems.append(
                f"size mismatch for {f.dst.name}: planned {f.size}, found {st.st_size}"
            )
        if mode == "hash" and f.kind == "blob" and f.sha_kind != "none":
            expected = dst.name.lower()
            digest = _digest_of(dst, f.sha_kind)   # type: ignore[arg-type]
            if digest is None:
                problems.append(f"could not hash {dst}")
            elif digest != expected:
                problems.append(
                    f"hash mismatch for {f.dst.name}: filename says {expected}, content hashes to {digest}"
                )
    return problems


# --------------------------------------------------------------------------- #
# journal (reqs. 2, 10a, 12) — crash-recovery marker inside the destination
#
# Format (v1)::
#
#     {"version": 1,
#      "state": "copying" | "committed",
#      "repo_id": "<org>/<name>", "style": "symlink"|"prune",
#      "src_model_dir": "<cache models-- dir>", "dest_model_dir": "<dest model dir>",
#      "cache_root": "..." | null, "total_bytes": N, "planned_files": N,
#      "started_at": "<iso8601 utc>", "dest_existed_before": bool}
#
# ``state`` flips copying → committed (atomic rewrite) after verification and
# *before* any destructive step; :func:`recover_journal` only ever deletes a
# destination whose journal still says ``copying`` (or none survived), which is
# what makes an interrupted PRUNE — where the verified destination becomes the
# only copy of the data — non-catastrophic.
# --------------------------------------------------------------------------- #
def _journal_file(dest_model_dir: Path) -> Path:
    return Path(dest_model_dir) / JOURNAL_NAME


def write_journal(dest_model_dir: Path | str, data: dict) -> None:
    """Atomically write the move journal into ``dest_model_dir`` (tmp + replace)."""
    payload = {"version": _JOURNAL_VERSION, **data}
    path = _journal_file(Path(dest_model_dir))
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read_journal(dest_model_dir: Path | str) -> dict | None:
    """The journal of ``dest_model_dir``; ``None`` when missing/corrupt (never raises)."""
    try:
        text = _journal_file(Path(dest_model_dir)).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def remove_journal(dest_model_dir: Path | str) -> bool:
    """Delete the journal; ``True`` when one existed."""
    return _safe_unlink(_journal_file(Path(dest_model_dir)))


def _walk_journals(root: Path) -> list[Path]:
    """All journal files under ``root`` (never descending into symlinked dirs, req. 14)."""
    out: list[Path] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            p = Path(entry.path)
            if entry.name == JOURNAL_NAME and not entry.is_dir(follow_symlinks=False):
                out.append(p)
            elif entry.is_dir(follow_symlinks=False):
                stack.append(p)
    return out


def recover_journal(
    cache_root: str | os.PathLike[str] | None,
    dest_root: str | os.PathLike[str] | None,
) -> list[dict]:
    """Clean up after moves that were killed mid-flight (req. 12; SP-10 startup hook).

    Two sweeps, both never raising for ordinary IO errors (recorded as actions):

    1. **cache root** — ``models--*.hfmove-old-*`` dirs and stray ``*.hfmove-new``
       temp links: when the sibling cache entry exists and is a *symlink*, the
       swap committed and the old dir is stale garbage → delete it (req. 12);
       when the sibling is missing, checkpoint A happened without B → rename the
       old dir back to its original name (restores the source); an ambiguous
       pair is left alone.
    2. **dest root** — every ``.hf-move-journal.json``: a journal still saying
       ``"copying"`` whose destination was *not* committed (no cache symlink
       resolving to it) marks a half-copied destination → delete the whole dest
       dir (the source is untouched in that state).  Journals saying
       ``"committed"``, or destinations that pre-existed with user content, are
       never deleted — only their journal is removed once no recovery work
       remains.  Returns one dict per action (``action``, paths, details).
    """
    actions: list[dict] = []
    cache_p = _abs_path(cache_root) if cache_root else None
    dest_p = _abs_path(dest_root) if dest_root else None

    # -- sweep 1: swap artefacts in the cache root ------------------------------#
    if cache_p is not None and _lexists(cache_p):
        try:
            entries = sorted(os.scandir(cache_p), key=lambda e: e.name)
        except OSError as exc:
            actions.append({"action": "scan_failed", "path": str(cache_p), "error": str(exc)})
            entries = []
        for entry in entries:
            name = entry.name
            p = Path(entry.path)
            if _OLD_SUFFIX in name and entry.is_dir(follow_symlinks=False):
                base_name = name.split(_OLD_SUFFIX, 1)[0]
                sibling = cache_p / base_name
                if _lexists(sibling) and sibling.is_symlink():
                    try:
                        _rmtree_no_follow(p)
                        actions.append({"action": "removed_old_dir", "path": str(p)})
                    except OSError as exc:
                        actions.append(
                            {"action": "remove_failed", "path": str(p), "error": str(exc)}
                        )
                elif not _lexists(sibling):
                    try:
                        os.replace(p, sibling)   # undo checkpoint A (req. 12)
                        actions.append({"action": "restored_source_dir", "path": str(sibling)})
                    except OSError as exc:
                        actions.append(
                            {"action": "restore_failed", "path": str(p), "error": str(exc)}
                        )
                else:
                    actions.append(
                        {"action": "left_ambiguous_pair", "path": str(p),
                         "detail": f"{sibling} exists and is not a symlink"}
                    )
            elif name.endswith(_NEW_SUFFIX) and p.is_symlink():
                if _safe_unlink(p):
                    actions.append({"action": "removed_temp_link", "path": str(p)})

    # -- sweep 2: journals under the destination root ----------------------------#
    if dest_p is not None and _lexists(dest_p):
        for jpath in sorted(_walk_journals(dest_p), key=str):
            jdir = jpath.parent
            data = read_journal(jdir) or {}
            repo_id = str(data.get("repo_id") or "?")
            src_name = Path(str(data.get("src_model_dir") or "")).name
            state = str(data.get("state") or "")
            dest_existed_before = bool(data.get("dest_existed_before"))

            committed = False
            if cache_p is not None and src_name:
                link = cache_p / src_name
                if _lexists(link) and link.is_symlink():
                    committed = _realpath(link) == _realpath(jdir)

            if committed or state != _STATE_COPYING or dest_existed_before:
                # keep the destination (committed, foreign journal state, or it held
                # user content before the move — recovery must never destroy that);
                # sweep 1 already repaired/restored cache-side artefacts.
                remove_journal(jdir)
                action = (
                    "removed_journal_after_commit" if committed
                    else ("kept_dest_unknown_state" if state != _STATE_COPYING
                          else "kept_partial_dest_preexisting")
                )
                actions.append({"action": action, "journal": str(jpath),
                                "dest": str(jdir), "repo_id": repo_id})
            else:
                try:
                    _rmtree_no_follow(jdir)   # half-copied destination (req. 12)
                    actions.append({"action": "removed_partial_dest", "dest": str(jdir),
                                    "repo_id": repo_id})
                except OSError as exc:
                    actions.append({"action": "remove_failed", "path": str(jdir),
                                    "error": str(exc)})
    return actions


# --------------------------------------------------------------------------- #
# copy primitives (req. 10b)
# --------------------------------------------------------------------------- #
class _CancelingReader:
    """Read proxy driving :func:`shutil.copyfileobj` with cancel + progress hooks.

    ``copyfileobj`` repeatedly calls ``read(length)`` on its source, so checking
    cancellation and accumulating bytes inside that one method gives *per-chunk*
    granularity (reqs. 10b/13) while the copy itself stays the standard-lib
    streaming call the test plan injects faults into.
    """

    __slots__ = ("_raw", "_cancel", "_on_read", "total")

    def __init__(self, raw, cancel: Any = None,
                 on_read: Callable[[int], None] | None = None) -> None:
        self._raw = raw
        self._cancel = cancel
        self._on_read = on_read
        self.total = 0

    def readable(self) -> bool:   # copyfileobj sanity-checks this attribute
        return True

    def read(self, size: int = -1):
        if self._cancel is not None:
            self._cancel.raise_if_cancelled()      # per-chunk cancel (req. 10b/13)
        data = self._raw.read(size)
        n = len(data) if data else 0
        if n and self._on_read is not None:
            self.total += n
            self._on_read(n)
        return data


def _copy_file(
    src: Path | str,
    dst: Path | str,
    *,
    cancel: Any = None,
    part: bool = False,
    on_read: Callable[[int], None] | None = None,
) -> int:
    """Stream-copy one file in :data:`CHUNK_SIZE` pieces; returns bytes copied.

    Blob copies (``part=True``) land at ``<name>.part`` first and are then
    ``os.replace``-d onto the final name, so a crash never leaves a truncated
    blob under its final name (req. 10b).  mtime (and atime) are preserved from
    the source via ``os.utime(ns=...)`` — HF doesn't require it but keeps
    ``trees/`` bookkeeping consistent.
    """
    src_p, dst_p = Path(src), Path(dst)
    st_before = os.stat(src_p)   # follows symlinks on purpose: copy resolved content
    out_p = dst_p.parent / (dst_p.name + _PART_SUFFIX) if part else dst_p
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with open(src_p, "rb") as sfh, open(out_p, "wb") as dfh:
        reader = _CancelingReader(sfh, cancel=cancel, on_read=on_read)
        shutil.copyfileobj(reader, dfh, CHUNK_SIZE)   # the test plan's injection point
        copied = reader.total
    os.utime(out_p, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    if part:
        os.replace(out_p, dst_p)
    return copied


def _swap_symlink(link_path: Path, target_dir: Path) -> None:
    """Atomically point ``link_path`` at ``target_dir`` via temp link + replace.

    The temp link carries the contract name ``<name>.hfmove-new`` (req. 10f)
    and the target is **absolute** — relative text would resolve against the
    cache root, not this directory, if anything ever re-parents the link.
    """
    tmp = link_path.parent / f"{link_path.name}{_NEW_SUFFIX}"
    _safe_unlink(tmp)
    os.symlink(str(target_dir), tmp)
    os.replace(tmp, link_path)


# --------------------------------------------------------------------------- #
# commit phases (reqs. 10f, 11) — each raises MoveFailed with settled semantics
# --------------------------------------------------------------------------- #
def _commit_symlink(plan: MovePlan, warnings: list[str], rollback_dest) -> None:
    """Swap the cache entry for a directory symlink to ``dest`` (req. 10f SYMLINK).

    Checkpoint A renames the source dir aside (``<name>.hfmove-old-<ts>``);
    B creates the temp link and ``os.replace``-s it onto the original path.
    Failure at A ⇒ nothing changed on the cache side, so the verified
    destination copy is cleaned up via ``rollback_dest`` and we report
    ``rolled_back=True``.  Failure between A and B undoes A (rename back) and
    removes the temp link; only a failure to restore itself downgrades the
    outcome to ``rolled_back=False`` with a manual-recovery warning.
    """
    src = Path(plan.src_model_dir)
    dest = Path(plan.dest_model_dir)
    name = src.name
    old = src.parent / f"{name}{_OLD_SUFFIX}{time.time_ns()}"
    tmp_link = src.parent / f"{name}{_NEW_SUFFIX}"

    try:
        os.rename(src, old)                       # checkpoint A — atomic, same dir
    except OSError as exc:
        rollback_dest()                           # source untouched; drop the verified copy
        raise MoveFailed(exc, rolled_back=True) from exc

    committed = False
    try:
        _swap_symlink(src, dest)                  # checkpoints B1/B2 (atomic replace)
        committed = True
    except OSError as exc:
        _safe_unlink(tmp_link)
        restored = False
        try:
            os.rename(old, src)                   # undo checkpoint A (req. 11)
            restored = True
        except OSError:
            pass
        if restored:
            raise MoveFailed(exc, rolled_back=True) from exc
        warnings.append(
            f"could not restore {src} from {old}; the model data is intact in both "
            "places — manual recovery may be needed"
        )
        raise MoveFailed(exc, rolled_back=False) from exc

    # committed: opportunistic removal of the stale source copy (req. 10f last step)
    try:
        _rmtree_no_follow(old)
    except OSError as exc:
        warnings.append(
            f"committed; stale copy left at {old}: {exc} (recover_journal cleans it up)"
        )


def _prune_hub_store(
    cache_root: Path, dirname: str, blob_names: list[str], warnings: list[str]
) -> None:
    """Hub-store bookkeeping after a PRUNE commit (reqs. 9, 10f).

    Rebuilds the blob index **fresh** from disk at commit time — that is what
    makes sequential multi-model batches safe (the risk note's "recompute
    refcounts after each model"): a blob shared by two models moved in one
    operation survives the first move (sidecar rewritten) and is only removed
    with the second, when this model really was the last referrer.  A hub blob
    is deleted *only* when its referrer set equals exactly this model's line;
    every other case keeps it — a leak is safe, a deletion is not.
    """
    if not blob_names:
        return
    index = build_blob_index(cache_root)          # metadata-only, ms even on huge caches
    want = set(blob_names)
    ours_prefix = f"{dirname}/blobs/"
    for real_path in sorted(index.keys(), key=str):
        ref = index[real_path]
        if not ref.is_hub_blob or real_path.name not in want:
            continue
        name = real_path.name
        ours = f"{ours_prefix}{name}"
        refs_set = set(ref.referrers)
        sidecar = Path(str(real_path) + ".refs")
        if refs_set == {ours}:
            # exclusively this model's → remove the blob and its bookkeeping (req. 10f)
            for victim in (real_path, sidecar, Path(str(real_path) + ".lock")):
                try:
                    _safe_unlink(victim)
                except OSError as exc:   # pragma: no cover - _safe_unlink guards
                    warnings.append(f"could not remove {victim}: {exc}")
        elif ours in refs_set:
            # shared → keep the blob, atomically drop this model's line from .refs
            try:
                if not _lexists(sidecar):
                    continue   # nothing to rewrite; keeping is always safe
                lines = sidecar.read_text(
                    encoding="utf-8", errors="surrogateescape"
                ).splitlines()
                kept = [line for line in lines if line.strip() != ours]
                if len(kept) == len(lines):
                    continue   # our line isn't there after all — leave untouched
                tmp = sidecar.with_name(sidecar.name + f".tmp{os.getpid()}")
                tmp.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
                os.replace(tmp, sidecar)
            except OSError as exc:
                warnings.append(
                    f"could not rewrite {sidecar}: {exc} (blob kept — safe)"
                )
        # else: we are not referenced anymore — keep the blob (when in doubt, keep)


def _commit_prune(plan: MovePlan, warnings: list[str]) -> None:
    """Detach from the cache: remove the source dir and prune hub bookkeeping.

    The verified destination is the model's new home *before* anything here
    runs, so failures after the source removal are non-fatal for data safety:
    hub-store/lock cleanup problems degrade to warnings (a safe leak), while a
    failed source removal raises ``MoveFailed(rolled_back=False)`` pointing at
    the intact destination.
    """
    src = Path(plan.src_model_dir)
    cache_root = plan.cache_root
    dirname = src.name

    if _lexists(src):
        try:
            _rmtree_no_follow(src)                # req. 14: never follows symlinks
        except OSError as exc:
            raise MoveFailed(
                RuntimeError(
                    f"source removal failed after a verified copy — the model data "
                    f"is intact at {plan.dest_model_dir}: {exc}"
                ),
                rolled_back=False,
            ) from exc

    if cache_root is not None and _lexists(cache_root):
        blob_names = sorted({Path(f.dst).name for f in plan.files if f.kind == "blob"})
        try:
            _prune_hub_store(cache_root, dirname, blob_names, warnings)
        except OSError as exc:   # pragma: no cover - helper guards its IO; belt & braces
            warnings.append(f"hub-store cleanup incomplete: {exc}")
        lockdir = cache_root / ".locks" / dirname
        if _lexists(lockdir):
            try:
                _rmtree_no_follow(lockdir)   # the model's own lock dir (req. 10f)
            except OSError as exc:
                warnings.append(f"could not remove {lockdir}: {exc}")


def _copy_tree(
    src_root: Path,
    dst_root: Path,
    *,
    progress: Callable[[int, int, str], None] | None = None,
    cancel: Any = None,
    message: str = "copying",
) -> tuple[int, int]:
    """Recursive tree copy preserving symlinks as links; returns ``(bytes, entries)``.

    Used by cross-filesystem re-points only (req. 4).  Symlinked directories
    stay links (never descended into, req. 14); regular files stream through
    :func:`_copy_file` with mtime preservation and per-chunk cancel checks.
    """
    entries = _iter_files(src_root)
    done_box = [0]
    total_estimate = 0
    for p, _rel in entries:
        try:
            total_estimate += os.lstat(p).st_size
        except OSError:
            pass
    bytes_copied = 0
    for p, rel in entries:
        if cancel is not None:
            cancel.raise_if_cancelled()
        dst = dst_root / rel
        st = os.lstat(p)   # OSError propagates — execute_move wraps it with rollback
        if _stat_mod.S_ISLNK(st.st_mode):
            raw = os.readlink(p)          # keep the exact text (relative stays valid inside the moved tree)
            dst.parent.mkdir(parents=True, exist_ok=True)
            _safe_unlink(dst)
            os.symlink(raw, dst)
            continue
        def _on_read(n: int) -> None:
            done_box[0] += n
            if progress is not None:
                progress(done_box[0], total_estimate, f"{message} {rel}")
        bytes_copied += _copy_file(p, dst, cancel=cancel, on_read=_on_read)
    return bytes_copied or done_box[0], len(entries)


def _compare_trees(a: Path, b: Path) -> list[str]:
    """Entry-wise comparison of two trees (re-point verification): same entries,
    same kinds — symlink text equal on both sides, regular-file sizes equal."""
    problems: list[str] = []
    ea = {rel: p for p, rel in _iter_files(a)}
    eb = {rel: p for p, rel in _iter_files(b)}
    for rel in sorted(set(ea) | set(eb)):
        pa, pb = ea.get(rel), eb.get(rel)
        if pa is None or pb is None:
            problems.append(f"re-point tree mismatch at {rel}: "
                            f"{'missing in destination' if pb is None else 'unexpected in destination'}")
            continue
        la, lb = os.lstat(pa), os.lstat(pb)
        if _stat_mod.S_ISLNK(la.st_mode) or _stat_mod.S_ISLNK(lb.st_mode):
            try:
                ra, rb = os.readlink(pa), os.readlink(pb)
            except OSError as exc:
                problems.append(f"cannot read link {rel}: {exc}")
                continue
            if _stat_mod.S_ISLNK(la.st_mode) != _stat_mod.S_ISLNK(lb.st_mode) or (
                _stat_mod.S_ISLNK(la.st_mode) and ra != rb
            ):
                problems.append(f"re-point link mismatch at {rel}: {ra!r} vs {rb!r}")
        elif la.st_size != lb.st_size:
            problems.append(f"re-point size mismatch at {rel}: {la.st_size} vs {lb.st_size}")
    return problems


# --------------------------------------------------------------------------- #
# execute (reqs. 10–14)
# --------------------------------------------------------------------------- #
def execute_move(
    plan: MovePlan,
    progress: Callable[[int, int, str], None] | None = None,
    cancel: Any = None,
    *,
    verify: Literal["size", "hash"] = "size",
) -> MoveResult:
    """Run a planned move; returns only when the move **committed** (req. 10).

    ``progress`` is anything callable as ``(done_bytes, total_bytes, message)``
    — SP-07's :class:`~hf_analyst.workers.ProgressReporter` fits directly.
    ``cancel`` is a :class:`~hf_analyst.workers.CancelToken` (duck-typed:
    ``raise_if_cancelled()``/``is_cancelled()``); cancellation during the copy
    phase rolls the destination back and re-raises
    :class:`~hf_analyst.models.Cancelled` **as-is** so the worker maps it to
    ``cancelled()`` (req. 13).  Cancellation is never checked inside a commit
    (renames are sub-second; req. 13).

    Any other pre-commit failure removes the partial destination and re-raises
    as :class:`MoveFailed` with ``rolled_back=True`` (req. 11); failures past a
    commit point report where the data survived instead.

    ``verify="hash"`` opts into content hashing of every identifiably-named blob
    before committing (default "size", req. 10e).
    """
    if plan is None or plan.src_model_dir is None or plan.dest_model_dir is None:
        raise ValueError("execute_move needs a complete MovePlan (src/dest set)")
    if not isinstance(plan.style, MoveStyle):   # tolerate hand-built plans with raw strings
        plan.style = MoveStyle(str(plan.style).strip().lower())
    t0 = time.perf_counter()
    src = Path(plan.src_model_dir)
    if not _lexists(src):
        raise MoveFailed(
            FileNotFoundError(f"source model dir vanished before execute: {src}"),
            rolled_back=False,
        )

    warnings: list[str] = list(plan.warnings)
    try:
        if plan.is_repoint:
            result = _execute_repoint(plan, progress=progress, cancel=cancel,
                                      warnings=warnings)
        else:
            result = _execute_materialize(plan, progress=progress, cancel=cancel,
                                          verify_mode=verify, warnings=warnings)
    except MoveFailed:
        raise                            # commit stages settle their own semantics
    except Cancelled:
        raise                            # inner handler already rolled back (req. 13)

    result.duration_s = time.perf_counter() - t0
    result.warnings = warnings + result.warnings
    logger.info(
        "move %s → %s (%s): %d entries, %s in %.2f s%s",
        plan.repo_id, plan.dest_model_dir, plan.style.value,
        result.files_copied, format_bytes(result.moved_bytes), result.duration_s,
        f", {len(result.warnings)} warning(s)" if result.warnings else "",
    )
    return result


def _execute_materialize(
    plan: MovePlan,
    *,
    progress: Callable[[int, int, str], None] | None,
    cancel: Any,
    verify_mode: Literal["size", "hash"],
    warnings: list[str],
) -> MoveResult:
    """Copy-style execute (both non-re-point styles): copy → verify → commit."""
    src = Path(plan.src_model_dir)
    dest = Path(plan.dest_model_dir)
    dest_existed = _lexists(dest)
    pre_existing_content = dest_existed and not _dir_is_empty(dest)

    def rollback_dest() -> None:
        """req. 11 — remove the partial destination (source is untouched here).

        The subplan's safety argument assumes the destination did not exist
        before; when it *did* (empty dir, or ``overwrite=True``) only this run's
        artefacts are removed and leftovers are reported for manual inspection.
        """
        if not _lexists(dest):
            return
        try:
            if not pre_existing_content:
                _rmtree_no_follow(dest)
            else:
                remove_journal(dest)
                for p, rel in _iter_files(dest):
                    if p.name.endswith(_PART_SUFFIX):
                        _safe_unlink(p)
                warnings.append(
                    f"destination pre-existed with content; partial copies may remain "
                    f"at {dest} — inspect manually"
                )
        except OSError as exc:
            warnings.append(f"rollback cleanup failed for {dest}: {exc}")

    try:
        # a. destination tree + journal (req. 10a)
        dest.mkdir(parents=True, exist_ok=True)
        journal = {
            "state": _STATE_COPYING,
            "repo_id": plan.repo_id,
            "style": plan.style.value,
            "src_model_dir": str(src),
            "dest_model_dir": str(dest),
            "cache_root": str(plan.cache_root) if plan.cache_root is not None else None,
            "total_bytes": plan.total_bytes,
            "planned_files": len(plan.files),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "dest_existed_before": pre_existing_content,
        }
        write_journal(dest, journal)

        # b–d. copy phase: real files first (blobs/refs/trees/meta), links last
        total = plan.total_bytes
        done_box = [0]
        for f in plan.files:
            if cancel is not None:
                cancel.raise_if_cancelled()          # between files (req. 10b)
            dst_p = Path(f.dst)
            msg = f"copying {dst_p.name}"
            if f.kind == "link" and f.link_target is not None:
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                _safe_unlink(dst_p)   # stale stub under overwrite; never follow into it
                os.symlink(f.link_target, dst_p)    # relative, computed at plan time (req. 10d)
                continue
            if progress is not None:
                progress(min(done_box[0], total), total, msg)

            def _on_read(n: int, _msg: str = msg) -> None:
                done_box[0] += n
                if progress is not None:
                    progress(done_box[0], total, _msg)

            _copy_file(f.src, dst_p, cancel=cancel,
                       part=(f.kind == "blob"), on_read=_on_read)

        # e. verify before anything destructive (req. 10e)
        problems = verify_tree(plan, mode=verify_mode)
        if problems:
            raise MoveVerificationError(problems)

        # promote the journal to "committed" *before* any destructive step —
        # recover_journal keys its safety decisions off this flip.
        write_journal(dest, {**journal, "state": "committed"})

        # f. commit (req. 10f)
        if plan.style is MoveStyle.PRUNE:
            _commit_prune(plan, warnings)
        else:
            _commit_symlink(plan, warnings, rollback_dest)

        # g. drop the journal and report (req. 10g)
        remove_journal(dest)
        return MoveResult(
            moved_bytes=plan.total_bytes,
            files_copied=len(plan.files),
            duration_s=0.0,
            warnings=[],
            dest_model_dir=dest,
            style=plan.style,
        )
    except Cancelled:
        rollback_dest()
        raise
    except Exception as exc:
        rollback_dest()
        raise MoveFailed(exc, rolled_back=True) from exc


def _execute_repoint(
    plan: MovePlan,
    *,
    progress: Callable[[int, int, str], None] | None,
    cancel: Any,
    warnings: list[str],
) -> MoveResult:
    """Re-point execute (req. 4): move the target dir (rename or copy+verify), re-symlink.

    Same filesystem ⇒ one atomic ``os.replace`` of the target directory; a failed
    symlink swap is undone by replacing it back.  Cross-filesystem ⇒ stream-copy
    + full tree comparison first, then swap the link, and only delete the old
    tree last (never before the verified copy is live).
    """
    src_link = Path(plan.src_model_dir)
    dest = Path(plan.dest_model_dir)
    if not _lexists(src_link) or not src_link.is_symlink():
        raise MoveFailed(
            RuntimeError(f"source is no longer a symlink (stale re-point plan): {src_link}"),
            rolled_back=False,
        )
    target = _realpath(src_link)
    if not target.is_dir():
        raise MoveFailed(FileNotFoundError(f"current symlink target missing: {target}"),
                         rolled_back=False)

    dest_existed = _lexists(dest)
    pre_existing_content = dest_existed and not _dir_is_empty(dest)

    def rollback_dest() -> None:
        if not _lexists(dest) or pre_existing_content:
            return   # never destroy content that pre-dated this operation
        try:
            remove_journal(dest)
            _rmtree_no_follow(dest)
        except OSError as exc:
            warnings.append(f"rollback cleanup failed for {dest}: {exc}")

    probe = _nearest_existing(dest)
    try:
        same_fs = os.stat(target).st_dev == os.stat(probe).st_dev
    except OSError:
        same_fs = False   # unknown ⇒ take the conservative copy path

    moved_bytes = 0
    entries_moved = 0
    swapped = False

    def journal_payload(state: str) -> dict:
        return {
            "state": state,
            "repo_id": plan.repo_id,
            "style": f"{plan.style.value}-repoint",
            "src_model_dir": str(src_link),
            "dest_model_dir": str(dest),
            "cache_root": str(plan.cache_root) if plan.cache_root is not None else None,
            "total_bytes": plan.total_bytes,
            "planned_files": 0,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "dest_existed_before": pre_existing_content,
        }

    try:
        if same_fs:
            # The atomic rename must land on a *fresh* (or empty) destination, so
            # the journal is written only after the move — the window it covers is
            # the sub-millisecond swap that follows (cross-FS journals cover the copy).
            entries_moved = len(_iter_files(target))
            moved_bytes = plan.total_bytes
            # req. 7: execute creates the destination directories (preflight stays pure)
            dest.parent.mkdir(parents=True, exist_ok=True)
            # atomic directory move; rename semantics accept an empty existing dest,
            # a non-empty one raises OSError ENOTEMPTY (preflight already gated it).
            os.replace(target, dest)
            write_journal(dest, journal_payload(_STATE_COPYING))
        else:
            dest.mkdir(parents=True, exist_ok=True)
            write_journal(dest, journal_payload(_STATE_COPYING))
            moved_bytes, entries_moved = _copy_tree(
                target, dest, progress=progress, cancel=cancel,
                message="re-pointing target tree",
            )
            problems = _compare_trees(target, dest)
            if problems:
                raise MoveVerificationError(problems)

        try:
            _swap_symlink(src_link, dest)   # the cache entry now points at the new home
            swapped = True
        except OSError as exc:
            _safe_unlink(src_link.parent / f"{src_link.name}{_NEW_SUFFIX}")
            restored = not same_fs          # cross-FS: the target never moved — nothing to undo
            if same_fs and _lexists(dest):
                try:
                    os.replace(dest, target)   # undo the atomic directory move (req. 11 spirit)
                    restored = True
                except OSError:
                    warnings.append(
                        f"could not move {dest} back to {target}; the cache symlink is "
                        "dangling — recover_journal / manual repair may be needed"
                    )
                    restored = False
            if not restored:
                raise MoveFailed(exc, rolled_back=False) from exc
            rollback_dest()                 # remove the partial cross-FS copy (no-op same-FS)
            raise MoveFailed(exc, rolled_back=True) from exc

        if not same_fs:
            # committed: remove the old tree last — never before the verified copy is live
            try:
                _rmtree_no_follow(target)
            except OSError as exc:
                warnings.append(
                    f"old target tree left at {target}: {exc} "
                    f"(the verified copy at {dest} is live)"
                )
        remove_journal(dest)
    except MoveFailed:
        raise
    except Cancelled:
        if not swapped:
            rollback_dest()
        raise
    except Exception as exc:
        if not swapped and same_fs and _lexists(dest) and not _lexists(target):
            try:
                os.replace(dest, target)   # undo the rename; nothing else to clean
            except OSError:
                rollback_dest()
        elif not swapped:
            rollback_dest()
        raise MoveFailed(exc, rolled_back=True) from exc

    return MoveResult(
        moved_bytes=moved_bytes,
        files_copied=entries_moved,
        duration_s=0.0,
        warnings=[],
        dest_model_dir=dest,
        style=plan.style,
    )
