"""Filesystem operations for HF Cache Analyst — SP-08 "Move" and SP-09 "Delete" / "Redownload".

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

The SP-09 sections below the Move engine add the other two operations:

* **Delete** (:func:`plan_delete` / :func:`execute_delete`) — permanent,
  symlink-aware, refcount-safe deletion behind the hard ``confirmed=True``
  gate.  The plan is pure; the execute re-authorises every path (under the
  cache root, or a recorded ``unlink_and_target`` target) and re-verifies every
  orphan hub blob against a freshly rebuilt index — when in doubt, keep.
* **Redownload** (:func:`redownload` / :func:`redownload_many`) — resumes an
  incomplete snapshot through ``huggingface_hub.snapshot_download`` with the
  kwargs the installed version really supports (no ``resume_download`` in
  1.x), forwarding bytes to the progress reporter; errors become
  ``RedownloadResult.error`` instead of raising.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import os
import shutil
import stat as _stat_mod
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from .models import (
    Cancelled,
    LayoutKind,
    ModelEntry,
    MoveStyle,
    RootKind,
    root_for_model,
)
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
    "build_folder_destination_dir",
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
    # -- SP-09 Delete ---------------------------------------------------------- #
    "DeleteNotConfirmed",
    "DeleteBlocked",
    "DeleteEntry",
    "DeletePlan",
    "DeleteResult",
    "DeleteBatchResult",
    "plan_delete",
    "execute_delete",
    "DELETE_BLOCK_CODES",
    # -- SP-09 Redownload ------------------------------------------------------ #
    "RedownloadResult",
    "RedownloadBatchResult",
    "redownload",
    "redownload_many",
    "SNAPSHOT_DOWNLOAD_KWARGS",
    "snapshot_download",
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
    # -- SP-14 additions (appended with defaults) -----------------------------
    root_kind: RootKind = RootKind.HF_CACHE
    layout: LayoutKind = LayoutKind.HF_HUB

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
def _coerce_layout(layout: Any) -> LayoutKind:
    """Tolerant ``LayoutKind`` coercion (raw strings / ``None`` ⇒ HF_HUB default)."""
    if isinstance(layout, LayoutKind):
        return layout
    if layout is None:
        return LayoutKind.HF_HUB
    try:
        return LayoutKind(str(layout).strip().lower())
    except (ValueError, TypeError):
        return LayoutKind.HF_HUB


def _coerce_root_kind(kind: Any) -> RootKind:
    if isinstance(kind, RootKind):
        return kind
    try:
        return RootKind(str(kind).strip().lower())
    except (ValueError, TypeError):
        return RootKind.HF_CACHE


def _is_hf_layout_model(model: ModelEntry) -> bool:
    """True when ``model`` lives in an HF hub-layout root (``models--*`` + blobs)."""
    return _coerce_layout(getattr(model, "layout", LayoutKind.HF_HUB)) is LayoutKind.HF_HUB


def build_folder_destination_dir(
    dest_root: str | os.PathLike[str], org: str, name: str
) -> Path:
    """``<dest_root>/<org>/<name>`` when ``org`` is non-empty else ``<dest_root>/<name>``.

    Folder-layout models (LM Studio / Unsloth / generic folders) may be flat
    (``<name>`` only) or publisher/model shaped.  Same traversal guards as
    :func:`build_destination_dir`; never resolves symlinks.
    """
    root = _abs_path(dest_root)
    org_s = str(org or "").strip()
    name_s = str(name or "").strip()
    if not name_s:
        raise MoveBlocked("folder model has no name — cannot derive a destination", "unsupported")
    parts: list[tuple[str, str]] = []
    if org_s:
        parts.append(("org", org_s))
    parts.append(("name", name_s))
    for label, part in parts:
        if Path(part).is_absolute() or "/" in part or "\\" in part:
            raise MoveBlocked(
                f"invalid folder model {label} part: {part!r} (must be a single path component)",
                "unsupported",
            )
        if part in (".", "..") or ".." in Path(part).parts:
            raise MoveBlocked(
                f"invalid folder model {label} part: {part!r} ('..' component)",
                "unsupported",
            )
    return root.joinpath(*[p for _lbl, p in parts])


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
    if not repo_id and not (model.org or model.name):
        raise MoveBlocked("model carries no repo_id — cannot derive a destination", "unsupported")
    if dest_root is None or not str(dest_root).strip():
        raise MoveBlocked(f"no destination given for {repo_id}", "unsupported")

    layout = _coerce_layout(getattr(model, "layout", LayoutKind.HF_HUB))
    root_kind = _coerce_root_kind(getattr(model, "root_kind", RootKind.HF_CACHE))

    # SP-14: resolve the model's root from scan.roots (by root_id, with a
    # real-path fallback); a legacy scan without roots falls back to
    # ``scan.cache_root`` for HF models.
    model_root = root_for_model(scan, model) if scan is not None else None
    if model_root is not None:
        root_kind = _coerce_root_kind(getattr(model_root, "kind", root_kind))
        if layout is LayoutKind.HF_HUB and model_root.layout is not LayoutKind.UNKNOWN:
            layout = _coerce_layout(model_root.layout)

    dest_root_p = _abs_path(dest_root)
    if layout is LayoutKind.HF_HUB:
        dest_model_dir = build_destination_dir(dest_root_p, repo_id)   # may raise 'unsupported'
    else:
        dest_model_dir = build_folder_destination_dir(
            dest_root_p, model.org, model.name or repo_id
        )

    # -- source resolution ----------------------------------------------------#
    cache_root: Path | None = None
    if model_root is not None and model_root.path is not None:
        cache_root = _abs_path(model_root.path)
    elif scan is not None and getattr(scan, "cache_root", None) is not None:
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
    if getattr(model, "read_only", False) or (
        model_root is not None and bool(getattr(model_root, "read_only", False))
    ):
        raise MoveBlocked(f"source model/root is read-only: {src}", "read_only_source")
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
    elif layout is LayoutKind.HF_HUB:
        files, total_bytes = _plan_content(src, dest_model_dir, table, warnings)
    else:
        files, total_bytes = _plan_folder_content(model, src, dest_model_dir, warnings)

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
        root_kind=root_kind,
        layout=layout,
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
    if (
        style is MoveStyle.PRUNE
        and not is_repoint
        and scan is not None
        and layout is LayoutKind.HF_HUB
    ):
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


def _plan_folder_content(
    model: ModelEntry,
    src: Path,
    dest_model_dir: Path,
    warnings: list[str],
) -> tuple[list[PlannedFile], int]:
    """Enumerate a folder-layout move (SP-14 req. 10): flatten to real files.

    Every file in ``model.files`` becomes a real (dereferenced) copy at
    ``<dest>/<org>/<name>/<rel_path>`` — the destination is self-contained and
    never contains symlinks.  ``total_bytes`` sums the real file sizes to copy,
    deduplicating shared/hardlinked files once per model.  Broken links are
    skipped with a warning (never copied as dangling entries).
    """
    from .models import FileEntry  # local import keeps the module import-light

    entries: list[Any] = list(getattr(model, "files", None) or ())
    if not entries:
        # Hand-built entries without a file list: fall back to the disk walk.
        for p, rel in _iter_files(src):
            entries.append(FileEntry(rel_path=rel, snapshot_path=p, chain=trace_chain(p)))

    files: list[PlannedFile] = []
    total = 0
    seen_inodes: set[tuple[int, int]] = set()
    seen_rel: set[str] = set()
    hardlinked = 0
    for fe in entries:
        rel = str(getattr(fe, "rel_path", "") or "").lstrip("/")
        if not rel or ".." in Path(rel).parts or Path(rel).is_absolute():
            warnings.append(f"folder file skipped (unsafe relative path): {rel!r}")
            continue
        if rel in seen_rel:
            continue
        seen_rel.add(rel)
        src_p = getattr(fe, "snapshot_path", None)
        src_p = Path(src_p) if src_p is not None else (src / rel)
        chain = getattr(fe, "chain", None) or trace_chain(src_p)
        real = (
            chain.final_target
            if chain is not None and chain.final_exists and chain.final_target is not None
            else None
        )
        if real is None:
            if _lexists(src_p):
                warnings.append(f"folder file skipped (broken link): {rel}")
            else:
                warnings.append(f"folder file skipped (missing): {rel}")
            continue
        try:
            st = os.stat(real)
        except OSError as exc:
            warnings.append(f"folder file skipped ({rel}): {exc}")
            continue
        if _stat_mod.S_ISDIR(st.st_mode):
            warnings.append(f"folder entry skipped (directory): {rel}")
            continue
        if not _stat_mod.S_ISREG(st.st_mode):
            warnings.append(f"folder entry skipped (not a regular file): {rel}")
            continue
        files.append(
            PlannedFile(
                src=src_p,
                dst=dest_model_dir / Path(rel),
                size=int(st.st_size),
                kind="meta",
                sha_kind="none",
            )
        )
        ino = (int(st.st_dev), int(st.st_ino))
        if ino not in seen_inodes:
            seen_inodes.add(ino)
            total += int(st.st_size)
            if int(getattr(st, "st_nlink", 1)) > 1:
                hardlinked += 1
    if hardlinked:
        warnings.append(
            f"{hardlinked} file(s) are hardlinked elsewhere — copied as independent real "
            "files (the other model keeps its own directory entries)"
        )
    files.sort(key=lambda f: str(f.dst))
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
    # SP-14: folder moves flatten to real files — no symlinks inside the destination.
    if _coerce_layout(getattr(plan, "layout", LayoutKind.HF_HUB)) is not LayoutKind.HF_HUB:
        dest_root = Path(plan.dest_model_dir)
        if _lexists(dest_root):
            for p, rel in _iter_files(dest_root):
                try:
                    lst = os.lstat(p)
                except OSError:
                    continue
                if _stat_mod.S_ISLNK(lst.st_mode):
                    problems.append(f"unexpected symlink in flattened destination: {rel}")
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

    if _coerce_layout(getattr(plan, "layout", LayoutKind.HF_HUB)) is not LayoutKind.HF_HUB:
        # SP-14 req. 10: folder roots have no hub refs/locks/blob store — PRUNE
        # simply removes the source model directory (never following symlinks).
        if _lexists(src):
            try:
                _rmtree_no_follow(src)
            except OSError as exc:
                raise MoveFailed(
                    RuntimeError(
                        f"source removal failed after a verified copy — the model data "
                        f"is intact at {plan.dest_model_dir}: {exc}"
                    ),
                    rolled_back=False,
                ) from exc
        return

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
            "root_kind": getattr(plan.root_kind, "value", str(plan.root_kind)),
            "layout": getattr(plan.layout, "value", str(plan.layout)),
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
                       part=(
                           f.kind == "blob"
                           or (
                               _coerce_layout(getattr(plan, "layout", LayoutKind.HF_HUB))
                               is not LayoutKind.HF_HUB
                               and f.kind != "link"
                           )
                       ), on_read=_on_read)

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
            "root_kind": getattr(plan.root_kind, "value", str(plan.root_kind)),
            "layout": getattr(plan.layout, "value", str(plan.layout)),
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


# =========================================================================== #
# SP-09 — DELETE section
# =========================================================================== #
#: req. 4 — the exhaustive set of refusal codes for :class:`DeleteBlocked`.
DELETE_BLOCK_CODES = (
    "read_only",
    "outside_cache_root",
    "unsafe_path",
    "missing_cache_root",
)
_DEFAULT_DELETE_BLOCK_REASONS = {
    "read_only": "the cache or model sits on a read-only mount — delete disabled",
    "outside_cache_root": "refusing to delete a path outside the cache root (stale/hand-edited plan?)",
    "unsafe_path": "refusing to delete an unsafe path (root, cache root, or mismatched target)",
    "missing_cache_root": "the delete plan carries no cache root — nothing can be authorised",
}


class DeleteNotConfirmed(Exception):
    """``execute_delete`` was called without the hard ``confirmed=True`` gate (req. 3).

    Raised *before* anything is touched: the UI passes ``True`` only after the
    :class:`~hf_analyst.ui.dialogs.DeleteDialog` two-step confirmation.
    """


class DeleteBlocked(Exception):
    """A delete was refused before touching anything; ``code`` is one of
    :data:`DELETE_BLOCK_CODES` (accepts the acceptance form
    ``DeleteBlocked("read_only")`` as well as ``DeleteBlocked(reason, code)``).
    """

    def __init__(self, reason_or_code: str = "", code: str = "") -> None:
        if not code and reason_or_code in DELETE_BLOCK_CODES:
            self.code = reason_or_code
            self.reason = _DEFAULT_DELETE_BLOCK_REASONS.get(self.code, self.code)
        else:
            self.code = code or ""
            self.reason = reason_or_code or (
                _DEFAULT_DELETE_BLOCK_REASONS.get(self.code, "") if self.code else ""
            )
        text = f"{self.code}: {self.reason}" if self.code and self.reason else (
            self.reason or self.code or "delete blocked"
        )
        super().__init__(text)

    def __str__(self) -> str:
        return super().__str__()


# --------------------------------------------------------------------------- #
# delete plan / result records (reqs. 1, 5)
# --------------------------------------------------------------------------- #
@dataclass
class DeleteEntry:
    """One model's delete decision inside a :class:`DeletePlan`.

    ``action``: ``delete_dir`` — the cache entry is a real directory and is
    removed; ``unlink_only`` — the cache entry is a symlink to an external
    target, only the symlink goes (0 bytes of data freed); ``unlink_and_target``
    — the symlink *and* the recorded ``target`` directory are removed.
    ``target`` is the resolved data directory the entry refers to (``real_path``
    for symlinked models, the model dir itself otherwise).
    """

    model: ModelEntry
    action: Literal["unlink_only", "unlink_and_target", "delete_dir"] = "delete_dir"
    target: Path | None = None
    bytes_freed: int = 0


@dataclass
class DeletePlan:
    """A pure, mutation-free delete plan (reqs. 1, 2).

    ``bytes_freed`` is the sum of the per-entry numbers; ``locks_to_remove``
    are the model-owned ``<cache_root>/.locks/<models--…>`` dirs;
    ``refs_to_rewrite`` are the hub ``.refs`` sidecars that lose this plan's
    referrer lines while their blob survives.  The SP-09 additions appended
    with defaults: ``cache_root`` (authorises every path in ``execute_delete``),
    ``orphan_blobs`` (hub blobs to delete — plan-created orphans plus
    pre-existing refcount-0 orphans, re-verified at execute time) and
    ``kept_shared_blobs`` (hub blobs kept because a referrer survives).
    """

    entries: list[DeleteEntry] = field(default_factory=list)
    bytes_freed: int = 0
    locks_to_remove: list[Path] = field(default_factory=list)
    refs_to_rewrite: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # -- SP-09 additions (appended with defaults) -----------------------------
    cache_root: Path | None = None
    orphan_blobs: list[Path] = field(default_factory=list)
    kept_shared_blobs: list[Path] = field(default_factory=list)


@dataclass
class DeleteResult:
    """Outcome of one :func:`execute_delete` (req. 5); partial failures are
    collected in ``errors``/``warnings``, never raised."""

    deleted_models: list[str] = field(default_factory=list)
    freed_bytes: int = 0
    removed_blobs: list[Path] = field(default_factory=list)
    kept_shared_blobs: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class DeleteBatchResult:
    """Aggregate of per-root :class:`DeleteResult` runs (SP-14 req. 11).

    The UI uses this for the status line / error box; the existing
    :class:`DeleteResult` contract is unchanged.
    """

    deleted_models: list[str] = field(default_factory=list)
    freed_bytes: int = 0
    removed_blobs: list[Path] = field(default_factory=list)
    kept_shared_blobs: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    results: list[DeleteResult] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# delete helpers
# --------------------------------------------------------------------------- #
def _path_of(model: ModelEntry) -> Path | None:
    """Absolute model-dir path of a :class:`ModelEntry` (``None`` when unset)."""
    return _abs_path(model.path) if model.path is not None else None


def _model_dirname(model: ModelEntry) -> str:
    """On-disk ``models--…`` dirname (from the path when present)."""
    p = _path_of(model)
    return p.name if p is not None else model.dirname


def _is_link(path: Path) -> bool:
    """True when ``path`` is a symlink (``lstat``; missing ⇒ False, never raises)."""
    try:
        return _stat_mod.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def _regular_bytes_under(root: Path, *, skip_sidecars: bool = False) -> int:
    """Sum of regular-file ``lstat`` sizes under ``root`` — symlinks count 0.

    Never follows symlinks (a snapshot link to a blob outside the tree is not
    double-counted).  ``skip_sidecars`` ignores ``*.refs``/``*.lock``
    bookkeeping files (delete accounting counts blobs only, req. 5).
    """
    total = 0
    try:
        walker = os.walk(root, followlinks=False)
        for dirpath, _dirnames, filenames in walker:
            for fn in filenames:
                if skip_sidecars and fn.endswith(_SIDE_CAR_SUFFIXES):
                    continue
                try:
                    st = os.lstat(os.path.join(dirpath, fn))
                except OSError:
                    continue
                if _stat_mod.S_ISREG(st.st_mode):
                    total += st.st_size
    except OSError:  # pragma: no cover - os.walk swallows most errors itself
        pass
    return total


def _blob_file_bytes(model_dir: Path) -> int:
    """Regular-file blob bytes under ``<model_dir>/blobs`` (symlinks count 0)."""
    return _regular_bytes_under(model_dir / "blobs", skip_sidecars=True)


def _folder_shared_file_warnings(model: ModelEntry, model_dir: Path) -> list[str]:
    """SP-14 req. 11 — warn about folder files shared with other models.

    Shared via hardlink (``st_nlink > 1``) or via a symlink whose target lies
    outside the model directory.  Deleting this model only unlinks its own
    directory entries; the other model's entries (and the shared content) stay.
    """
    entries: list[tuple[Path, Path | None]] = []
    files = list(getattr(model, "files", None) or ())
    if files:
        for fe in files:
            p = getattr(fe, "snapshot_path", None)
            chain = getattr(fe, "chain", None)
            target = (
                chain.final_target
                if chain is not None and chain.final_exists and chain.final_target is not None
                else None
            )
            if p is None and target is None:
                continue
            entries.append((Path(p) if p is not None else Path(target), target))
    else:
        for p, _rel in _iter_files(model_dir):
            ch = trace_chain(p)
            entries.append((p, ch.final_target if ch.final_exists else None))
    shared = 0
    base = _realpath(model_dir)
    for p, target in entries:
        real = _abs_path(target) if target is not None else _realpath(p)
        try:
            if not _is_within(real, base):
                shared += 1
                continue
            if int(getattr(os.stat(real), "st_nlink", 1)) > 1:
                shared += 1
        except OSError:
            continue
    if shared:
        return [
            f"{model.repo_id or model_dir.name}: {shared} file(s) are shared with other "
            "models (hardlink/symlink) — deleting removes only this model's directory; "
            "the other model's copy stays"
        ]
    return []


def _refs_sidecar_for(blob_path: Path) -> Path:
    """``<blob>.refs`` path of a hub blob."""
    return Path(str(blob_path) + ".refs")


def _referrer_dirname(line: str) -> str:
    """Model dirname of a ``models--…/blobs/<sha>`` referrer line ('' if none)."""
    stripped = line.strip()
    if "/blobs/" not in stripped:
        return ""
    return stripped.split("/blobs/", 1)[0]


def _rewrite_refs_sidecar(
    sidecar: Path, drop_dirnames: set[str], warnings: list[str]
) -> bool:
    """Atomically drop ``drop_dirnames``' referrer lines from a ``.refs`` sidecar.

    tmp file + ``os.replace`` (req. 4).  An emptied sidecar is deleted **only
    if the blob itself is gone** — otherwise it is rewritten empty.  Returns
    True when the file changed.
    """
    try:
        text = sidecar.read_text(encoding="utf-8", errors="surrogateescape")
    except FileNotFoundError:
        return False
    except OSError as exc:
        warnings.append(f"could not read {sidecar}: {exc} (blob kept — safe)")
        return False
    lines = text.splitlines()
    kept: list[str] = []
    changed = False
    for line in lines:
        if _referrer_dirname(line) in drop_dirnames:
            changed = True
            continue
        kept.append(line)
    if not changed:
        return False
    blob = Path(str(sidecar)[: -len(".refs")]) if str(sidecar).endswith(".refs") else None
    if not kept and (blob is None or not _lexists(blob)):
        _safe_unlink(sidecar)          # empty AND the blob is gone → drop the sidecar
        return True
    try:
        tmp = sidecar.with_name(sidecar.name + f".tmp{os.getpid()}")
        tmp.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
        os.replace(tmp, sidecar)
    except OSError as exc:
        warnings.append(f"could not rewrite {sidecar}: {exc} (blob kept — safe)")
        return False
    return True


# --------------------------------------------------------------------------- #
# plan_delete (reqs. 1, 2)
# --------------------------------------------------------------------------- #
def plan_delete(
    models: Sequence[ModelEntry],
    include_target: bool = False,
    *,
    delete_targets: Iterable[str] | None = None,
    cache_root: str | os.PathLike[str] | None = None,
) -> DeletePlan:
    """Build a :class:`DeletePlan` for ``models`` — **pure**, deletes nothing (req. 2).

    Refcounts come from a fresh, metadata-only :func:`build_blob_index` (lstat /
    readlink / small ``.refs`` reads — zero blob content).  Rules (req. 1):

    * non-symlinked model → ``delete_dir``, ``bytes_freed = size_exclusive +
      orphan share``; a hub blob becomes an orphan when **every** referrer
      belongs to a data-deleting model of this plan (freed once, attributed to
      the last referrer in plan order); blobs still referenced by an unselected
      model stay (``kept_shared_blobs`` + ``refs_to_rewrite``);
    * ``external_symlink`` model → ``unlink_only`` (0 bytes) by default;
      ``unlink_and_target`` when ``include_target=True`` or its repo id is in
      ``delete_targets`` → frees ``size_logical`` + orphan share;
    * also lists ``locks_to_remove`` and ``refs_to_rewrite``;
    * pre-existing refcount-0 hub blobs (not ``.incomplete``) join
      ``orphan_blobs`` (garbage collection, re-verified at execute time).

    ``delete_targets`` / ``cache_root`` are keyword-only SP-09 conveniences for
    the per-model dialog choices and the scan's root; positional calls stay
    exactly ``plan_delete(models, include_target=False)``.
    """
    plan = DeletePlan()
    chosen = list(models or [])
    if cache_root is not None:
        plan.cache_root = _abs_path(cache_root)
    if not chosen:
        return plan

    # -- cache root: explicit > common parent of the model dirs -------------- #
    parents = sorted({_path_of(m).parent for m in chosen if m.path is not None}, key=str)
    if plan.cache_root is None:
        if parents:
            plan.cache_root = parents[0]
            if len(parents) > 1:
                plan.warnings.append(
                    f"models come from different cache roots; using {parents[0]}"
                )
        else:
            plan.warnings.append("cache root unknown: no model has a path")
    root = plan.cache_root

    targets = {str(t) for t in (delete_targets or ())}

    # -- fresh metadata-only blob index (refcounts as they are on disk) ------ #
    # SP-14: folder-layout models have no hub blob store — only HF-layout models
    # participate in refcount/orphan/refs logic.
    has_hf = any(_is_hf_layout_model(m) for m in chosen)
    index: dict[Path, Any] = {}
    if has_hf and root is not None and root.is_dir():
        try:
            index = build_blob_index(root)
        except OSError as exc:  # pragma: no cover - build_blob_index never raises
            plan.warnings.append(f"blob index unavailable: {exc}")

    hub_referrers: dict[Path, set[str]] = {}
    for real_path, ref in index.items():
        if not ref.is_hub_blob:
            continue
        for line in ref.referrers:
            dirname = _referrer_dirname(line)
            if dirname:
                hub_referrers.setdefault(real_path, set()).add(dirname)

    # -- one entry per model ------------------------------------------------- #
    deleting: set[str] = set()          # HF dirnames whose *data* is removed
    folder_paths: set[Path] = set()     # SP-14: folder-layout model dirs
    seen: set[Path] = set()
    for m in chosen:
        path = _path_of(m)
        if path is None:
            plan.warnings.append(f"{m.repo_id or '?'}: no path recorded — skipped")
            continue
        if path in seen:
            plan.warnings.append(f"{m.repo_id or path.name}: listed twice — skipped")
            continue
        seen.add(path)
        dirname = path.name
        hf_layout = _is_hf_layout_model(m)
        is_link = bool(m.external_symlink) or _is_link(path)
        if is_link:
            target = _abs_path(m.real_path) if m.real_path is not None else _realpath(path)
            want_target = (
                bool(include_target) or m.repo_id in targets or dirname in targets
            )
            action: Literal["unlink_only", "unlink_and_target", "delete_dir"] = (
                "unlink_and_target" if want_target else "unlink_only"
            )
        else:
            target = path
            action = "delete_dir"
        if root is not None and (path == root or not _is_within(path, root)):
            plan.warnings.append(
                f"{m.repo_id or dirname}: outside the cache root {root} — "
                "execute_delete will refuse"
            )
        if not _lexists(path):
            plan.warnings.append(f"{m.repo_id or dirname}: model directory is already gone")
        if m.read_only:
            plan.warnings.append(
                f"{m.repo_id or dirname}: read-only mount — execute_delete will refuse"
            )
        if m.incomplete_files and action != "unlink_only":
            plan.warnings.append(
                f"{m.repo_id or dirname}: {len(m.incomplete_files)} incomplete file(s) "
                "will be deleted too"
            )
        if not hf_layout:
            folder_paths.add(path)
            plan.warnings.extend(_folder_shared_file_warnings(m, path))
        plan.entries.append(DeleteEntry(model=m, action=action, target=target))
        if action in ("delete_dir", "unlink_and_target") and hf_layout:
            deleting.add(dirname)

    # -- orphan / kept hub blobs and the .refs sidecars ----------------------- #
    plan_dirnames = {
        _model_dirname(e.model) for e in plan.entries
        if _is_hf_layout_model(e.model)
    }
    orphan_sizes: dict[Path, int] = {}
    for real_path in sorted(hub_referrers, key=str):
        ref = index[real_path]
        ref_models = hub_referrers[real_path]
        if not (ref_models & plan_dirnames):
            continue                        # no model of this plan references it
        if ref_models <= deleting:
            orphan_sizes[real_path] = int(ref.size)
            plan.orphan_blobs.append(real_path)
        else:
            plan.kept_shared_blobs.append(real_path)
            plan.refs_to_rewrite.append(_refs_sidecar_for(real_path))
    # pre-existing orphans (refcount 0, never in-flight .incomplete downloads)
    for real_path in sorted(index, key=str):
        ref = index[real_path]
        if ref.is_hub_blob and ref.refcount == 0 and not ref.is_incomplete:
            plan.orphan_blobs.append(real_path)
    plan.orphan_blobs = sorted(set(plan.orphan_blobs), key=str)
    plan.kept_shared_blobs = sorted(set(plan.kept_shared_blobs), key=str)
    plan.refs_to_rewrite = sorted(set(plan.refs_to_rewrite), key=str)

    # -- per-entry bytes: orphan share attributed to the last referrer --------- #
    # Only *shared* orphans add bytes: an exclusive hub blob (refcount 1) is
    # already inside the model's ``size_exclusive`` (compute_sizes puts
    # ``refcount > 1`` blobs into ``size_shared``, everything else into
    # ``size_exclusive``), so counting it again would double-count it.
    for real_path, size in orphan_sizes.items():
        if int(index[real_path].refcount) <= 1:
            continue                     # exclusive blob — already in size_exclusive
        ref_models = hub_referrers[real_path] & deleting
        for entry in reversed(plan.entries):
            if _model_dirname(entry.model) in ref_models:
                entry.bytes_freed += size
                break
    for entry in plan.entries:
        hf_layout = _is_hf_layout_model(entry.model)
        if hf_layout:
            if entry.action == "delete_dir":
                entry.bytes_freed += max(0, int(entry.model.size_exclusive))
            elif entry.action == "unlink_and_target":
                entry.bytes_freed += max(0, int(entry.model.size_logical))
            # unlink_only frees only the symlink → 0 bytes of data
        else:
            # SP-14 req. 11: folder models count *measured regular-file bytes*
            # (symlinks count 0; no blob index, no .refs, no .locks).
            if entry.action == "delete_dir":
                entry.bytes_freed += _regular_bytes_under(_path_of(entry.model))
            elif entry.action == "unlink_and_target" and entry.target is not None:
                entry.bytes_freed += _regular_bytes_under(_abs_path(entry.target))
    plan.bytes_freed = sum(e.bytes_freed for e in plan.entries)

    # -- model-owned lock dirs (HF models only) -------------------------------- #
    if root is not None:
        for entry in plan.entries:
            if not _is_hf_layout_model(entry.model):
                continue
            lockdir = root / ".locks" / _model_dirname(entry.model)
            if _lexists(lockdir):
                plan.locks_to_remove.append(lockdir)
    return plan


# --------------------------------------------------------------------------- #
# execute_delete (reqs. 3–6)
# --------------------------------------------------------------------------- #
def execute_delete(
    plan: DeletePlan,
    confirmed: bool = False,
    progress: Callable[[int, int, str], None] | None = None,
    *,
    cancel: Any = None,
    mounts: "MountTable | None" = None,
) -> DeleteResult:
    """Run a :class:`DeletePlan` — permanent, symlink-aware, refcount-safe (reqs. 3–6).

    Hard gate first: ``confirmed`` must be **exactly** ``True`` or
    :class:`DeleteNotConfirmed` is raised and nothing is touched (req. 3).
    Then every path is authorised up front (req. 4): model dirs must be
    ``models--*`` dirs *under the plan's cache root*; an ``unlink_and_target``
    target is accepted only when it is the recorded target **and** matches what
    the cache symlink actually points at; lock dirs must sit in
    ``<cache>/.locks/``; sidecars/orphan blobs in ``<cache>/blobs/``.  Anything
    else → :class:`DeleteBlocked` before a single file is removed.

    Deletion order: entries (``unlink_only`` → ``os.unlink`` only; ``delete_dir``
    → ``shutil.rmtree`` never following a symlink; ``unlink_and_target`` →
    unlink the cache entry + remove the recorded target) → model lock dirs →
    atomic ``.refs`` rewrites → orphan hub blobs (re-verified against a
    **freshly rebuilt** index: only refcount-0, never ``.incomplete`` blobs are
    deleted; their ``.refs``/``.lock`` sidecars and now-empty ``<xx>`` dirs go
    too).  ``.huggingface-shared-blobs``, ``CACHEDIR.TAG`` and anything outside
    the cache root (except a recorded ``unlink_and_target`` target) are never
    touched.  Partial failures are collected in ``DeleteResult.errors`` /
    ``warnings`` — never raised.  Idempotent: an already-gone model is a
    warning, not an error.  ``cancel`` (a :class:`~hf_analyst.workers.CancelToken`)
    is honoured *between* models; already-deleted models stay deleted.
    """
    if confirmed is not True:
        raise DeleteNotConfirmed(
            "delete requires confirmed=True (the dialog's two-step confirmation gate)"
        )
    if plan is None:
        raise ValueError("execute_delete needs a DeletePlan")
    result = DeleteResult(kept_shared_blobs=list(plan.kept_shared_blobs or []))
    entries = list(plan.entries or [])
    cache_root = _abs_path(plan.cache_root) if plan.cache_root is not None else None
    if cache_root is None:
        raise DeleteBlocked("missing_cache_root")

    # ---- read-only gates (req. 4) ------------------------------------------ #
    table = mounts if mounts is not None else read_mounts()
    if table.is_read_only(cache_root):
        raise DeleteBlocked("read_only")
    for e in entries:
        p = _path_of(e.model)
        if getattr(e.model, "read_only", False):
            raise DeleteBlocked("read_only")
        if p is None:
            raise DeleteBlocked("model entry has no path", code="unsafe_path")
        if table.is_read_only(p):
            raise DeleteBlocked("read_only")
        if e.action == "unlink_and_target":
            if e.target is None:
                raise DeleteBlocked("unlink_and_target without a recorded target", code="unsafe_path")
            if table.is_read_only(_abs_path(e.target)):
                raise DeleteBlocked("read_only")

    # ---- path authorisation, all up front (req. 4) -------------------------- #
    for e in entries:
        p = _path_of(e.model)
        assert p is not None
        if p == cache_root or not _is_within(p, cache_root):
            raise DeleteBlocked(
                f"{p} is not under the cache root {cache_root}", code="outside_cache_root"
            )
        if _is_hf_layout_model(e.model) and not p.name.startswith("models--"):
            raise DeleteBlocked(f"{p} is not a models--* directory", code="unsafe_path")
        if p.parent == p:
            raise DeleteBlocked(f"{p} is a filesystem root", code="unsafe_path")
        if e.action == "unlink_and_target":
            tgt = _abs_path(e.target) if e.target is not None else None
            if tgt is None:
                raise DeleteBlocked("unlink_and_target without a recorded target", code="unsafe_path")
            if tgt.parent == tgt:
                raise DeleteBlocked(f"target {tgt} is a filesystem root", code="unsafe_path")
            if tgt == cache_root or _is_within(cache_root, tgt):
                raise DeleteBlocked(f"target {tgt} contains the cache root", code="unsafe_path")
            if _is_link(p) and _realpath(tgt) != _realpath(p):
                raise DeleteBlocked(
                    f"recorded target {tgt} does not match the symlink's target {_realpath(p)}",
                    code="unsafe_path",
                )
    for lockdir in plan.locks_to_remove or []:
        lp = _abs_path(lockdir)
        if lp.parent != cache_root / ".locks" or not lp.name.startswith("models--"):
            raise DeleteBlocked(
                f"lock dir {lp} is not under {cache_root / '.locks'}",
                code="outside_cache_root",
            )
    for sidecar in plan.refs_to_rewrite or []:
        sp = _abs_path(sidecar)
        if not _is_within(sp, cache_root / "blobs") or not sp.name.endswith(".refs"):
            raise DeleteBlocked(
                f"sidecar {sp} is not under {cache_root / 'blobs'}",
                code="outside_cache_root",
            )
    for blob in plan.orphan_blobs or []:
        bp = _abs_path(blob)
        if not _is_within(bp, cache_root / "blobs") or bp.name.startswith("."):
            raise DeleteBlocked(
                f"orphan blob {bp} is not under {cache_root / 'blobs'}",
                code="outside_cache_root",
            )

    # ---- entries ------------------------------------------------------------ #
    total = len(entries)
    deleted_dirnames: set[str] = set()
    gone_dirnames: set[str] = set()
    for idx, e in enumerate(entries):
        if cancel is not None:
            cancel.raise_if_cancelled()
        p = _path_of(e.model)
        assert p is not None
        repo = e.model.repo_id or p.name
        if not _lexists(p):
            result.warnings.append(f"{repo}: already gone — nothing to delete")
            gone_dirnames.add(p.name)
            continue
        try:
            if e.action == "unlink_only":
                if not _is_link(p):
                    result.errors.append(
                        f"{repo}: unlink_only expects a symlink but {p} is a real "
                        "directory — skipped (never removed by unlink_only)"
                    )
                    continue
                os.unlink(p)                       # the target dir is untouched (req. 4)
                deleted_dirnames.add(p.name)
            elif e.action == "delete_dir":
                if _is_link(p):
                    os.unlink(p)                   # never follow a symlink when deleting
                else:
                    if _is_hf_layout_model(e.model):
                        result.freed_bytes += _blob_file_bytes(p)
                    else:
                        # SP-14: folder models measure all regular-file bytes
                        result.freed_bytes += _regular_bytes_under(p)
                    _rmtree_no_follow(p)
                deleted_dirnames.add(p.name)
            elif e.action == "unlink_and_target":
                if _is_link(p):
                    os.unlink(p)
                elif p.is_dir():
                    if _is_hf_layout_model(e.model):
                        result.freed_bytes += _blob_file_bytes(p)
                    else:
                        result.freed_bytes += _regular_bytes_under(p)
                    _rmtree_no_follow(p)
                tgt = _abs_path(e.target) if e.target is not None else None
                if tgt is not None and tgt != p:
                    if _lexists(tgt):
                        if _is_hf_layout_model(e.model):
                            result.freed_bytes += _blob_file_bytes(tgt)
                        else:
                            result.freed_bytes += _regular_bytes_under(tgt)
                        _rmtree_no_follow(tgt)
                    else:
                        result.warnings.append(f"{repo}: target {tgt} already gone")
                deleted_dirnames.add(p.name)
            else:
                result.errors.append(f"{repo}: unknown action {e.action!r} — skipped")
                continue
        except OSError as exc:
            result.errors.append(f"{repo}: {type(exc).__name__}: {exc}")
            continue
        result.deleted_models.append(repo)
        if progress is not None:
            progress(idx + 1, max(total, 1), f"deleted {repo}")

    # ---- model-owned lock dirs (leave every other lock dir alone) ----------- #
    for lockdir in plan.locks_to_remove or []:
        lp = _abs_path(lockdir)
        if not _lexists(lp):
            continue
        try:
            _rmtree_no_follow(lp)
        except OSError as exc:
            result.warnings.append(f"could not remove lock dir {lp}: {exc}")

    # ---- surviving .refs sidecars lose this plan's referrer lines ----------- #
    drop = deleted_dirnames | gone_dirnames
    if drop:
        for sidecar in plan.refs_to_rewrite or []:
            sp = _abs_path(sidecar)
            if not _lexists(sp):
                continue
            try:
                _rewrite_refs_sidecar(sp, drop, result.warnings)
            except OSError as exc:  # pragma: no cover - helper guards its IO
                result.warnings.append(f"could not rewrite {sp}: {exc} (blob kept — safe)")

    # ---- orphan hub blobs, re-verified against a fresh index (reqs. 4, 6) --- #
    fresh: dict[str, Any] = {}
    if cache_root.is_dir():
        try:
            fresh = {str(k): v for k, v in build_blob_index(cache_root).items()}
        except OSError as exc:  # pragma: no cover - build_blob_index never raises
            result.warnings.append(f"could not re-index the hub store: {exc}")
    for blob in plan.orphan_blobs or []:
        bp = _abs_path(blob)
        ref = fresh.get(str(bp))
        if ref is None:
            continue                                # already gone (idempotent)
        # a .refs line whose model dir was just removed (or was already gone) is
        # stale bookkeeping, not a surviving referrer
        remaining = [r for r in ref.referrers if _referrer_dirname(r) not in drop]
        if remaining or ref.is_incomplete:
            result.warnings.append(
                f"kept hub blob {bp.name}: still referenced by {len(remaining)} model(s)"
            )
            result.kept_shared_blobs.append(bp)
            continue
        try:
            for victim in (bp, _refs_sidecar_for(bp), Path(str(bp) + ".lock")):
                _safe_unlink(victim)
            result.freed_bytes += int(ref.size)
            result.removed_blobs.append(bp)
        except OSError as exc:  # pragma: no cover - _safe_unlink guards
            result.errors.append(f"could not remove hub blob {bp}: {exc}")
            continue
        parent = bp.parent
        if parent.parent == cache_root / "blobs" and _dir_is_empty(parent):
            try:
                os.rmdir(parent)                    # the now-empty <xx> dir (req. 4)
            except OSError:  # pragma: no cover - raced with another writer
                pass

    result.kept_shared_blobs = sorted(set(result.kept_shared_blobs), key=str)
    if progress is not None and total:
        progress(total, total, "delete complete")
    logger.info(
        "delete: %d model(s) removed, %s freed, %d orphan blob(s)%s",
        len(result.deleted_models), format_bytes(result.freed_bytes),
        len(result.removed_blobs),
        f", {len(result.errors)} error(s)" if result.errors else "",
    )
    return result


# =========================================================================== #
# SP-09 — REDOWNLOAD section
# =========================================================================== #
#: kwargs :func:`redownload` passes to ``huggingface_hub.snapshot_download``
#: (ADL-40).  Chosen after inspecting the installed 1.33 signature: no
#: ``resume_download`` (removed in 1.x — resuming is automatic), no ``token``
#: (``HF_TOKEN`` / ``hf auth login`` are picked up by huggingface_hub itself and
#: tokens are never logged).  ``tqdm_class`` is added only when a progress
#: reporter is supplied and the installed signature supports it.
SNAPSHOT_DOWNLOAD_KWARGS = ("repo_id", "cache_dir", "revision")

#: test seam: resolved lazily to ``huggingface_hub.snapshot_download`` on first
#: use (keeps this module import-light and stdlib-only until a download runs).
snapshot_download: Callable[..., Any] | None = None


def _resolve_snapshot_download() -> Callable[..., Any]:
    """Return the snapshot_download callable (the module-level hook or hf_hub's)."""
    global snapshot_download
    fn = snapshot_download
    if fn is None:
        from huggingface_hub import snapshot_download as fn  # noqa: PLC0415 - lazy import
        snapshot_download = fn
    return fn


def _filter_supported_kwargs(
    fn: Callable[..., Any], wanted: dict[str, Any]
) -> dict[str, Any]:
    """Keep only keyword parameters ``fn`` really accepts (version tolerance)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return dict(wanted)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(wanted)
    return {k: v for k, v in wanted.items() if k in params}


def _progress_tqdm_class(progress: Callable[..., Any] | None, repo_id: str):
    """Minimal tqdm-compatible class forwarding ``update(n)`` to ``progress``.

    huggingface_hub 1.33 wraps whatever ``tqdm_class`` it is given in its own
    ``_AggregatedTqdm`` and builds its two top-level bars through
    ``_create_progress_bar`` — a class that is not a ``tqdm`` subclass receives
    plain kwargs (unit/unit_scale/total/initial/desc) and must offer
    ``update``/``refresh``/``set_description*``/``set_postfix_str``/``close``/
    context-manager support plus ``n``/``total``/``format_dict`` attributes.
    Every display method is a no-op (req. 7): bytes go to the reporter as
    ``progress(done, total, "downloading <repo>")`` (``total`` 0 ⇒ indeterminate).
    """

    class _RedownloadTqdm:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.n = 0
            self.total = kwargs.get("total") or 0
            self.desc = kwargs.get("desc") or ""
            self.format_dict: dict[str, Any] = {}

        def update(self, n: Any = 1) -> None:
            try:
                inc = int(n or 0)
            except (TypeError, ValueError):
                inc = 0
            self.n += inc
            if progress is not None and inc > 0:
                try:
                    progress(self.n, self.total, f"downloading {repo_id}")
                except Exception:  # a broken reporter must never kill a download
                    pass

        update_transfer = update

        def reset(self, total: Any = None) -> None:
            self.n = 0
            if total is not None:
                self.total = total

        # -- context manager + silent no-ops -------------------------------- #
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def __iter__(self):
            return iter(())

        def __bool__(self) -> bool:
            return True

        def close(self) -> None:
            pass

        def refresh(self) -> None:
            pass

        def display(self, *args: Any, **kwargs: Any) -> None:
            pass

        def clear(self, *args: Any, **kwargs: Any) -> None:
            pass

        def set_description(self, desc: Any = None, refresh: bool = True) -> None:
            pass

        def set_description_str(self, desc: Any = None, refresh: bool = True) -> None:
            pass

        def set_postfix(self, *args: Any, **kwargs: Any) -> None:
            pass

        def set_postfix_str(self, s: Any = "", refresh: bool = True) -> None:
            pass

        def write(self, s: Any, file: Any = None) -> None:
            pass

    return _RedownloadTqdm


@dataclass
class RedownloadResult:
    """Outcome of one :func:`redownload` (req. 7).

    ``resumed`` is True when the cache already held ``.incomplete`` blobs for
    the model before this call (the download continued a partial snapshot);
    ``downloaded_bytes`` is the cache-dir growth measured around the call;
    ``error`` carries any failure (``"ExcType: message"``) — never raised.
    """

    repo_id: str = ""
    downloaded_bytes: int = 0
    resumed: bool = False
    duration_s: float = 0.0
    error: str | None = None


@dataclass
class RedownloadBatchResult:
    """Aggregate of a sequential multi-model redownload (UI status line)."""

    models_downloaded: int = 0
    downloaded_bytes: int = 0
    duration_s: float = 0.0
    errors: list[str] = field(default_factory=list)
    results: list[RedownloadResult] = field(default_factory=list)


def _repo_dirname(repo_id: str) -> str:
    """``models--<org>--<name>`` for a validated repo id (``models--<name>`` if no org)."""
    org, sep, name = repo_id.partition("/")
    if sep and org and name:
        return f"models--{org}--{name}"
    return f"models--{repo_id}"


def _has_incomplete_files(model_dir: Path) -> bool:
    """True when ``<model_dir>/blobs`` holds any ``*.incomplete`` entry."""
    try:
        with os.scandir(model_dir / "blobs") as it:
            return any(e.name.endswith(".incomplete") for e in it)
    except OSError:
        return False


def redownload(
    repo_id: str,
    cache_dir: str | os.PathLike[str],
    *,
    revision: str = "main",
    progress: Callable[..., None] | None = None,
    cancel: Any = None,
) -> RedownloadResult:
    """Resume/complete one model download through ``huggingface_hub`` (req. 7).

    * ``repo_id`` is validated with ``huggingface_hub.utils.validate_repo_id``
      — invalid ids raise (``HFValidationError``, a ``ValueError`` subclass);
    * ``snapshot_download`` is called once with exactly the supported kwargs
      (:data:`SNAPSHOT_DOWNLOAD_KWARGS` + ``tqdm_class`` when ``progress`` is
      given and the signature has it) — **never** ``resume_download``;
    * cancellation: an in-flight ``snapshot_download`` cannot be aborted
      cleanly, so the token is checked **before** starting (⇒ :class:`Cancelled`)
      and between models by :func:`redownload_many`; a download that is running
      finishes (interrupted files stay ``.incomplete`` — recoverable);
    * offline/network/auth errors are captured into ``RedownloadResult.error``
      and never raised.  Tokens are never logged (none is passed at all).
    """
    from huggingface_hub.utils import validate_repo_id  # noqa: PLC0415 - lazy

    validate_repo_id(repo_id)                    # HFValidationError ⊂ ValueError (req. 7)
    if cache_dir is None:
        raise ValueError("redownload needs a cache_dir")
    cache = Path(cache_dir).expanduser().absolute()
    result = RedownloadResult(repo_id=repo_id)
    if cancel is not None and cancel.is_cancelled():
        raise Cancelled("redownload cancelled before start")

    result.resumed = _has_incomplete_files(cache / _repo_dirname(repo_id))

    fn = _resolve_snapshot_download()
    wanted: dict[str, Any] = {
        "repo_id": repo_id,
        "cache_dir": str(cache),
        "revision": revision,
    }
    if progress is not None:
        wanted["tqdm_class"] = _progress_tqdm_class(progress, repo_id)
    kwargs = _filter_supported_kwargs(fn, wanted)

    before = _regular_bytes_under(cache)
    t0 = time.perf_counter()
    try:
        fn(**kwargs)
    except Exception as exc:                     # offline / auth / repo missing → error field
        result.error = f"{type(exc).__name__}: {exc}"
        result.duration_s = time.perf_counter() - t0
        logger.warning("redownload %s failed: %s", repo_id, result.error)
        return result
    result.downloaded_bytes = max(0, _regular_bytes_under(cache) - before)
    result.duration_s = time.perf_counter() - t0
    if progress is not None:
        try:
            progress(1, 1, f"downloaded {repo_id}")
        except Exception:                        # pragma: no cover - reporter is caller code
            pass
    logger.info(
        "redownload %s: %s downloaded (resumed=%s) in %.2f s",
        repo_id, format_bytes(result.downloaded_bytes), result.resumed, result.duration_s,
    )
    return result


def redownload_many(
    repo_ids: Sequence[str],
    cache_dir: str | os.PathLike[str],
    *,
    revision: str = "main",
    progress: Callable[..., None] | None = None,
    cancel: Any = None,
) -> RedownloadBatchResult:
    """Run :func:`redownload` sequentially over ``repo_ids`` (SP-09 convenience).

    Cancellation is checked between models (``cancel.raise_if_cancelled()``);
    an invalid repo id is recorded as that model's error instead of aborting
    the whole batch.  ``RedownloadResult.error`` failures never raise.
    """
    batch = RedownloadBatchResult()
    t0 = time.perf_counter()
    for repo_id in repo_ids:
        if cancel is not None:
            cancel.raise_if_cancelled()
        try:
            res = redownload(
                repo_id, cache_dir, revision=revision, progress=progress, cancel=cancel
            )
        except Cancelled:
            raise
        except ValueError as exc:                # invalid repo id → that model's error
            res = RedownloadResult(repo_id=repo_id, error=f"ValueError: {exc}")
        batch.results.append(res)
        batch.downloaded_bytes += res.downloaded_bytes
        if res.error:
            batch.errors.append(f"{res.repo_id}: {res.error}")
        else:
            batch.models_downloaded += 1
    batch.duration_s = time.perf_counter() - t0
    return batch
