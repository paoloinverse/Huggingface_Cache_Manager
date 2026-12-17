"""Folder-layout model scanners (SP-12).

Scans *non-HF-hub* model storage — Unsloth Studio/Desktop model folders,
LM Studio libraries, arbitrary model folders — into the same
:class:`~hf_analyst.models.CacheScan` / :class:`~hf_analyst.models.ModelEntry`
vocabulary the HF scanner produces, so the rest of the app never cares where a
model physically lives.

Layouts recognised (2-level enumeration, never deeper for discovery):

* ``FLAT`` — ``<root>/<model>/...weights...`` (repo_id = ``<model>``);
* ``PUBLISHER_MODEL`` — ``<root>/<publisher>/<model>/...weights...``
  (repo_id = ``<publisher>/<model>``, the LM Studio / Unsloth org layout);
* ``HF_HUB`` — the root itself is an HF hub cache (``models--*`` or ``blobs/``)
  and scanning is delegated to :func:`hf_analyst.scanner.scan_cache`.

Rules (subplans/SP-12, ADL-47):

* stdlib + headless ``hf_analyst`` modules only — no Qt, no third-party;
* never raises on IO / permission / parse errors: per-model failures become
  ``UNKNOWN`` stub entries + a scan warning, permission problems are recorded
  on the model, and cancellation (``Cancelled``) is the only exception that
  propagates;
* only ``config.json`` / ``model.yaml`` at a model root are ever read as
  content, capped at 256 KiB, with parse errors tolerated;
* hidden files/dirs are excluded from display (``files``) but hidden regular
  files still count towards sizes; ``*.lock`` / ``*.refs`` sidecars are
  bookkeeping (``lock_files``), never display files;
* sizes dedupe hardlinks/symlinks by ``(st_dev, st_ino)`` inside a model and
  across models of a root, splitting ``size_shared`` / ``size_exclusive``.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .models import (
    CacheScan,
    CacheState,
    Cancelled,
    FileEntry,
    LayoutKind,
    LinkStatus,
    ModelEntry,
    ModelRoot,
    RootKind,
    StorageTier,
)
from .roots import detect_layout, root_id_for
from .scanner import (
    GGUF_QUANT_RE,
    LOCK_STALE_S,
    _CANONICAL_QUANT,
    _CONFIG_JSON_MAX_BYTES,
    _DTYPE_LABELS,
    _GGUF_QUANT_TOKENS,
    _annotate_quant_fields,
    _collapse_problems,
    _is_weight_name,
    _resolve_lenient,
    _safe_mtime,
    _transformers_label,
    MountTable,
    probe_cache_root,
    read_mounts,
    scan_cache,
    trace_chain,
)

__all__ = [
    "FOLDER_INCOMPLETE_PATTERNS",
    "scan_models_folder",
    "detect_folder_layout",
    "classify_folder_state",
    "folder_model_dirs",
    "collect_model_files",
    "folder_quants",
]

logger = logging.getLogger(__name__)

#: Incomplete-download markers recognised anywhere inside a folder model
#: (matched case-insensitively on the file name).
FOLDER_INCOMPLETE_PATTERNS: tuple[str, ...] = (
    "*.incomplete",
    "*.part",
    "*.partial",
    "*.download",
    "*.crdownload",
    "*.tmp",
)
_LOWER_INCOMPLETE_PATTERNS = tuple(p.lower() for p in FOLDER_INCOMPLETE_PATTERNS)

MAX_FOLDER_DEPTH = 8          # recursion cap inside one model dir
_CANCEL_EVERY = 200           # cancel poll every N files inside a walk
_YAML_QUANT_RE = re.compile(r"^(?:quantization|quant)\s*:\s*(.+)$", re.IGNORECASE)
_OK_STATUSES = frozenset({LinkStatus.REAL, LinkStatus.SYMLINK, LinkStatus.CASCADED})


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _abs_path(value) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(value))))


def _is_within(child: Path, parent: Path) -> bool:
    try:
        return child == parent or parent in child.parents
    except TypeError:  # pragma: no cover - defensive
        return False


def _dedupe(items) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items or ():
        text = str(item)
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _coerce_kind(kind) -> RootKind:
    if isinstance(kind, RootKind):
        return kind
    try:
        return RootKind(str(kind))
    except (ValueError, TypeError):
        return RootKind.MODELS_FOLDER


def _is_incomplete_name(name: str) -> bool:
    lower = name.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in _LOWER_INCOMPLETE_PATTERNS)


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# enumeration (req. 3)
# --------------------------------------------------------------------------- #
def _dir_has_weights(path: Path, max_depth: int, cancel=None) -> bool:
    """True when any weight file exists at or below ``path`` within ``max_depth``.

    ``max_depth=0`` checks direct children only; never raises; hidden entries
    are skipped; symlinked directories are followed with a visited-realpath set.
    """
    stack: list[tuple[Path, int]] = [(path, 0)]
    visited: set[str] = set()
    while stack:
        current, depth = stack.pop()
        try:
            real = os.path.realpath(current)
        except (OSError, ValueError):  # pragma: no cover - defensive
            real = str(current)
        if real in visited:
            continue
        visited.add(real)
        try:
            scanner = os.scandir(current)
        except OSError:
            continue
        try:
            with scanner:
                for entry in scanner:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    name = entry.name
                    if name.startswith("."):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=True)
                    except OSError:
                        is_dir = False
                    if is_dir:
                        if depth < max_depth:
                            stack.append((Path(entry.path), depth + 1))
                        continue
                    if _is_weight_name(name):
                        return True
        except OSError:
            continue
    return False


def _has_incomplete_marker(path: Path, max_depth: int = 3) -> bool:
    """Bounded recursive check for an incomplete-download marker under ``path``."""
    stack: list[tuple[Path, int]] = [(path, 0)]
    visited: set[str] = set()
    while stack:
        current, depth = stack.pop()
        try:
            real = os.path.realpath(current)
        except (OSError, ValueError):  # pragma: no cover
            real = str(current)
        if real in visited:
            continue
        visited.add(real)
        try:
            entries = os.scandir(current)
        except OSError:
            continue
        try:
            with entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        is_dir = False
                    if is_dir:
                        if depth < max_depth:
                            stack.append((Path(entry.path), depth + 1))
                    elif _is_incomplete_name(entry.name):
                        return True
        except OSError:
            continue
    return False


def folder_model_dirs(root, *, warnings: list[str] | None = None, cancel=None):
    """Enumerate folder models under ``root`` (req. 3).

    Returns ``[(model_dir, org, name, layout)]`` where layout is
    :attr:`LayoutKind.FLAT` for ``<root>/<model>`` and
    :attr:`LayoutKind.PUBLISHER_MODEL` for ``<root>/<publisher>/<model>``.
    Hidden entries, ``models--*`` leftovers, non-directories and directories
    without weights anywhere are skipped (a DEBUG line explains each skip).
    Unreadable directories and incomplete markers inside non-model directories
    are appended to ``warnings`` when given.  Never raises (except
    ``Cancelled`` from the token).
    """
    root = Path(root)
    out: list[tuple[Path, str, str, LayoutKind]] = []

    def warn(msg: str) -> None:
        if warnings is not None and msg not in warnings:
            warnings.append(msg)

    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError as exc:
        warn(f"cannot list folder root {root}: {exc}")
        logger.debug("folder_model_dirs: cannot list %s (%s)", root, exc)
        return out

    for entry in entries:
        if cancel is not None:
            cancel.raise_if_cancelled()
        name = entry.name
        if name.startswith("."):
            logger.debug("skip hidden entry %s", entry.path)
            continue
        if name.startswith("models--"):
            logger.debug("skip HF leftover %s", entry.path)
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=True)
        except OSError:
            is_dir = False
        if not is_dir:
            logger.debug("skip non-directory %s", entry.path)
            continue
        a = Path(entry.path)

        # unreadable first-level dir -> warning, not a model
        try:
            with os.scandir(a):
                pass
        except PermissionError as exc:
            warn(f"unreadable directory {a}: {exc}")
            continue
        except OSError as exc:
            warn(f"cannot read directory {a}: {exc}")
            continue

        # FLAT: weights directly inside `a`, or model metadata (config.json /
        # model.yaml) at `a`'s root with weights in quant subdirectories.
        # A publisher directory has neither, so it falls through to the
        # two-level <publisher>/<model> rule below (ADL-47).
        has_direct_weights = _dir_has_weights(a, 0, cancel=cancel)
        has_model_marker = _is_file(a / "config.json") or _is_file(a / "model.yaml")
        if has_direct_weights or (
            has_model_marker and _dir_has_weights(a, MAX_FOLDER_DEPTH, cancel=cancel)
        ):
            out.append((a, "", name, LayoutKind.FLAT))
            continue

        # PUBLISHER_MODEL: <publisher>/<model> holds weights (bounded depth 8)
        found_publisher_child = False
        try:
            children = sorted(os.scandir(a), key=lambda e: e.name)
        except OSError as exc:
            warn(f"cannot read directory {a}: {exc}")
            continue
        for child in children:
            if cancel is not None:
                cancel.raise_if_cancelled()
            if child.name.startswith("."):
                logger.debug("skip hidden entry %s", child.path)
                continue
            try:
                child_is_dir = child.is_dir(follow_symlinks=True)
            except OSError:
                child_is_dir = False
            if not child_is_dir:
                continue
            b = Path(child.path)
            if _dir_has_weights(b, MAX_FOLDER_DEPTH, cancel=cancel):
                out.append((b, name, child.name, LayoutKind.PUBLISHER_MODEL))
                found_publisher_child = True
            else:
                logger.debug("skip directory without weights %s", b)

        if found_publisher_child:
            continue
        logger.debug("skip directory without weights %s", a)
        if _has_incomplete_marker(a):
            warn(f"incomplete download markers in non-model directory: {a}")

    return out


# --------------------------------------------------------------------------- #
# recursive file walk (req. 4)
# --------------------------------------------------------------------------- #
@dataclass
class _WalkResult:
    files: list[FileEntry] = field(default_factory=list)          # display files (visible)
    sizes: dict[tuple[int, int], int] = field(default_factory=dict)  # (dev, ino) -> size
    problems: list[str] = field(default_factory=list)
    locks: list[Path] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)


def _walk_model_dir(model_dir: Path, *, cancel=None) -> _WalkResult:
    """Walk one model directory recursively (req. 4); never raises on IO."""
    res = _WalkResult()
    base = _resolve_lenient(Path(model_dir))
    stack: list[tuple[Path, str, int]] = [(base, "", 0)]
    visited_dirs: set[str] = set()
    seen_entries = 0

    while stack:
        current, rel_base, depth = stack.pop()
        try:
            real = os.path.realpath(current)
        except (OSError, ValueError):  # pragma: no cover
            real = str(current)
        if real in visited_dirs:
            continue
        visited_dirs.add(real)
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except PermissionError as exc:
            res.problems.append(f"permission denied: {rel_base or '.'}")
            logger.debug("walk: permission denied on %s (%s)", current, exc)
            continue
        except OSError as exc:
            res.problems.append(f"cannot read directory {rel_base or '.'}: {exc}")
            continue

        for entry in entries:
            seen_entries += 1
            if cancel is not None and seen_entries % _CANCEL_EVERY == 0:
                cancel.raise_if_cancelled()
            name = entry.name
            rel = f"{rel_base}/{name}" if rel_base else name
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                is_dir = False
            if is_dir:
                if name.startswith("."):
                    continue  # hidden dirs are skipped entirely
                if depth < MAX_FOLDER_DEPTH:
                    stack.append((Path(entry.path), rel, depth + 1))
                else:
                    logger.debug("walk: depth cap reached at %s", entry.path)
                continue

            # bookkeeping sidecars: locks collected, refs ignored, neither displayed
            if name.endswith(".lock"):
                res.locks.append(Path(entry.path))
                continue
            if name.endswith(".refs"):
                continue

            if _is_incomplete_name(name):
                res.incomplete.append(rel)

            chain = trace_chain(entry.path)
            size = 0
            ino_key: tuple[int, int] | None = None
            if chain.status in _OK_STATUSES and chain.final_exists and chain.final_target is not None:
                try:
                    st = os.stat(chain.final_target)
                    size = int(st.st_size)
                    ino_key = (st.st_dev, st.st_ino)
                except PermissionError:
                    res.problems.append(f"permission denied: {rel}")
                except OSError:
                    size = 0
            if chain.status is LinkStatus.BROKEN:
                res.problems.append(f"broken symlink: {rel}")
            elif chain.status is LinkStatus.LOOP:
                res.problems.append(f"symlink loop: {rel}")
            elif chain.status is LinkStatus.DENIED:
                res.problems.append(f"permission denied: {rel}")

            if ino_key is not None:
                res.sizes[ino_key] = size  # dedupe hardlinks / symlink aliases

            if name.startswith("."):
                continue  # hidden: counted in sizes, excluded from display
            res.files.append(
                FileEntry(
                    rel_path=rel,
                    snapshot_path=Path(entry.path),
                    chain=chain,
                    size=size,
                )
            )

    res.files = _annotate_quant_fields(res.files)
    res.files.sort(key=lambda f: f.rel_path)
    res.problems = sorted(set(res.problems))
    res.incomplete = sorted(set(res.incomplete))
    res.locks = sorted(set(res.locks), key=str)
    return res


def collect_model_files(model_dir, *, cancel=None) -> tuple[list[FileEntry], list[str]]:
    """All visible files & symlinks of one folder model, traced and annotated (req. 4).

    Returns ``(files, problems)``; hidden files are omitted from ``files`` (they
    still count in sizes via the internal walk), ``*.lock``/``*.refs`` sidecars
    are omitted, broken/loop/denied links produce problem strings.  Never raises
    on IO (``Cancelled`` from ``cancel`` propagates).
    """
    walk = _walk_model_dir(Path(model_dir), cancel=cancel)
    return walk.files, list(walk.problems)


# --------------------------------------------------------------------------- #
# quant detection (req. 5)
# --------------------------------------------------------------------------- #
def _folder_config_label(model_dir: Path) -> str | None:
    """Transformers label from ``<model_dir>/config.json`` (≤256 KiB, tolerant)."""
    cfg = model_dir / "config.json"
    try:
        st = cfg.stat()
        if not os.path.isfile(cfg) or st.st_size > _CONFIG_JSON_MAX_BYTES:
            logger.debug("folder config.json skipped (>256 KiB or not a file): %s", cfg)
            return None
        data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        logger.debug("folder config.json unreadable/unparseable — tolerated: %s", cfg)
        return None
    return _transformers_label(data)


def _normalize_quant_label(raw: str) -> str | None:
    """Normalise a ``model.yaml`` quant scalar into a compact label."""
    text = (raw or "").strip().strip("'\"").strip()
    if not text:
        return None
    match = GGUF_QUANT_RE.search(text)
    if match is not None:
        return _CANONICAL_QUANT[match.group(1).upper()]
    low = text.lower()
    if low in _DTYPE_LABELS:
        return _DTYPE_LABELS[low]
    label = re.sub(r"\s+", "-", text).upper()
    return label[:32] or None


def _model_yaml_quant(model_dir: Path) -> str | None:
    """Simple ``quantization:`` / ``quant:`` scalar from ``model.yaml`` (tolerant)."""
    yml = model_dir / "model.yaml"
    try:
        st = yml.stat()
        if not os.path.isfile(yml) or st.st_size > _CONFIG_JSON_MAX_BYTES:
            return None
        text = yml.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].strip()
        match = _YAML_QUANT_RE.match(stripped)
        if match is not None:
            return _normalize_quant_label(match.group(1))
    return None


def folder_quants(files, model_dir) -> tuple[list[str], str]:
    """Model-level quant labels + primary label for a folder model (req. 5).

    GGUF filename tokens in canonical order (mmproj excluded when other weights
    exist) → ``config.json`` transformers label appended → ``model.yaml``
    ``quantization:``/``quant:`` label only when neither of those produced one.
    No weights → ``([], "unknown")``; weights but nothing recognised →
    ``(["unknown"], "unknown")``; primary = quant of the largest weight file
    (ties alphabetical), else the config/yaml label.
    """
    path = Path(model_dir)
    files = _annotate_quant_fields(files)
    weight_files = [f for f in files if f.is_weight]
    if not weight_files:
        return [], "unknown"

    def is_mmproj(f: FileEntry) -> bool:
        return Path(str(f.rel_path)).name.lower().startswith("mmproj")

    others = [f for f in weight_files if not is_mmproj(f)]
    labelled = others if others else weight_files

    order = {token: i for i, token in enumerate(_GGUF_QUANT_TOKENS)}
    labels: list[str] = []
    seen: set[str] = set()
    for f in labelled:
        if f.quant and f.quant not in seen:
            seen.add(f.quant)
            labels.append(f.quant)
    labels.sort(key=lambda q: order.get(q, len(order)))

    config_label = _folder_config_label(path)
    if config_label is not None and config_label not in seen:
        labels.append(config_label)
        seen.add(config_label)

    yaml_label: str | None = None
    if not labels:
        yaml_label = _model_yaml_quant(path)
        if yaml_label is not None:
            labels.append(yaml_label)
            seen.add(yaml_label)

    if not labels:
        return ["unknown"], "unknown"

    candidates = [(f.size, f.quant) for f in weight_files if f.quant]
    if candidates:
        primary = min(candidates, key=lambda pair: (-pair[0], pair[1]))[1]
    else:
        primary = config_label or yaml_label or labels[0]
    return labels, primary


# --------------------------------------------------------------------------- #
# state classification (req. 6)
# --------------------------------------------------------------------------- #
def classify_folder_state(
    model_dir,
    files=None,
    problems=None,
    incomplete_files=None,
    locks=None,
) -> tuple[CacheState, list[str]]:
    """Classify one folder model (req. 6); returns ``(state, problems)``.

    ABORTED when the directory is missing/unreadable, empty, has no weight
    files, or any BROKEN/LOOP/DENIED chain; PARTIAL when incomplete-download
    markers exist; COMPLETE otherwise.  Locks never change the state (recorded
    in ``lock_files``/``stale_locks``).  Problems are deduped and collapsed.
    """
    path = Path(model_dir)
    probs: list[str] = [str(p) for p in (problems or [])]

    try:
        with os.scandir(path):
            pass
    except OSError as exc:
        probs.append(f"unreadable model directory ({exc})")
        return CacheState.ABORTED, _collapse_problems(_dedupe(probs))

    files = list(files or ())
    loops: list[str] = []
    denied: list[str] = []
    broken: list[str] = []
    for f in files:
        chain = getattr(f, "chain", None)
        if chain is None:
            continue
        if chain.status is LinkStatus.LOOP:
            loops.append(f"symlink loop: {f.rel_path}")
        elif chain.status is LinkStatus.DENIED:
            denied.append(f"permission denied: {f.rel_path}")
        elif chain.status is LinkStatus.BROKEN:
            broken.append(f"broken symlink: {f.rel_path}")
    if loops or denied or broken:
        probs.extend(sorted(loops) + sorted(denied) + sorted(broken))
        return CacheState.ABORTED, _collapse_problems(_dedupe(probs))

    if not files:
        probs.append("model directory is empty")
        return CacheState.ABORTED, _collapse_problems(_dedupe(probs))

    has_weight = any(
        getattr(f, "is_weight", False) or _is_weight_name(getattr(f, "rel_path", ""))
        for f in files
    )
    if not has_weight:
        probs.append("no model weights found")
        return CacheState.ABORTED, _collapse_problems(_dedupe(probs))

    incompletes = sorted(set(str(p) for p in (incomplete_files or ())))
    if incompletes:
        probs.extend(f"incomplete download: {p}" for p in incompletes)
        return CacheState.PARTIAL, _collapse_problems(_dedupe(probs))

    return CacheState.COMPLETE, _collapse_problems(_dedupe(probs))


# --------------------------------------------------------------------------- #
# folder layout detection (deliverable)
# --------------------------------------------------------------------------- #
def detect_folder_layout(path) -> LayoutKind:
    """Layout of a folder root: ``HF_HUB``, ``FLAT``, ``PUBLISHER_MODEL`` or ``UNKNOWN``."""
    p = Path(path)
    try:
        if detect_layout(p) is LayoutKind.HF_HUB:
            return LayoutKind.HF_HUB
    except (OSError, ValueError):  # pragma: no cover - detect_layout never raises
        pass
    try:
        models = folder_model_dirs(p)
    except Exception:  # pragma: no cover - defensive
        return LayoutKind.UNKNOWN
    if not models:
        return LayoutKind.UNKNOWN
    layouts = {layout for _d, _org, _name, layout in models}
    if layouts == {LayoutKind.FLAT}:
        return LayoutKind.FLAT
    return LayoutKind.PUBLISHER_MODEL


# --------------------------------------------------------------------------- #
# one model (internal)
# --------------------------------------------------------------------------- #
def _stub_model(
    mdir: Path,
    org: str,
    name: str,
    layout: LayoutKind,
    rid: str,
    kind: RootKind,
    table: MountTable,
    root_real: Path,
    reason: str,
) -> ModelEntry:
    path = _abs_path(mdir)
    real_path = _resolve_lenient(path)
    entry = ModelEntry(
        repo_id=f"{org}/{name}" if org else name,
        org=org,
        name=name,
        path=path,
        real_path=real_path,
        state=CacheState.UNKNOWN,
        problems=[f"scan failed: {reason}"],
        root_id=rid,
        root_kind=kind,
        layout=layout,
    )
    try:
        entry.external_symlink = path.is_symlink() and not _is_within(real_path, root_real)
    except OSError:  # pragma: no cover
        entry.external_symlink = False
    entry.mount = table.for_path(real_path)
    entry.read_only = table.is_read_only(real_path)
    return entry


def _scan_one_folder_model(
    mdir: Path,
    org: str,
    name: str,
    layout: LayoutKind,
    *,
    root_real: Path,
    rid: str,
    kind: RootKind,
    table: MountTable,
    cfg: Config,
    cancel=None,
) -> tuple[ModelEntry, dict[tuple[int, int], int]]:
    path = _abs_path(mdir)
    real_path = _resolve_lenient(path)
    repo_id = f"{org}/{name}" if org else name
    entry = ModelEntry(repo_id=repo_id, org=org, name=name)
    entry.path = path
    entry.real_path = real_path
    try:
        entry.external_symlink = path.is_symlink() and not _is_within(real_path, root_real)
    except OSError:  # pragma: no cover
        entry.external_symlink = False
    entry.root_id = rid
    entry.root_kind = kind
    entry.layout = layout
    entry.snapshots = []
    entry.refs = {}
    entry.shared_blobs = []
    entry.mount = table.for_path(real_path)
    entry.read_only = table.is_read_only(real_path)

    walk = _walk_model_dir(path, cancel=cancel)
    files = walk.files
    entry.files = files
    entry.chains = {f.rel_path: f.chain for f in files if f.chain is not None}
    entry.quantizations, entry.primary_quant = folder_quants(files, path)
    entry.size_logical = sum(walk.sizes.values())
    entry.size_shared = 0  # filled across models of the root later

    entry.lock_files = [str(p) for p in walk.locks]
    now = time.time()
    entry.stale_locks = [
        str(p)
        for p in walk.locks
        if (_safe_mtime(p) is not None and (now - _safe_mtime(p)) > LOCK_STALE_S)
    ]
    entry.incomplete_files = list(walk.incomplete)
    entry.state, entry.problems = classify_folder_state(
        path,
        files=files,
        problems=walk.problems,
        incomplete_files=entry.incomplete_files,
        locks=walk.locks,
    )

    try:
        entry.storage_tier = cfg.tier_for(real_path)
    except Exception:  # pragma: no cover - tier_for never raises on sane input
        entry.storage_tier = StorageTier.UNKNOWN

    logger.info(
        "folder model %s: state=%s logical=%d B quants=%s primary=%s files=%d",
        repo_id, entry.state.value, entry.size_logical,
        ",".join(entry.quantizations) or "-", entry.primary_quant, len(files),
    )
    return entry, dict(walk.sizes)


# --------------------------------------------------------------------------- #
# scan_models_folder (req. 1, 2, 7)
# --------------------------------------------------------------------------- #
def scan_models_folder(
    root_path,
    *,
    root_id: str = "",
    kind=RootKind.MODELS_FOLDER,
    config: Config | None = None,
    mounts: MountTable | None = None,
    progress=None,
    cancel=None,
    source: str = "",
) -> CacheScan:
    """Scan one folder-layout root into a :class:`CacheScan` (req. 1–7).

    Never raises for IO/permission/parse problems (``Cancelled`` propagates);
    delegates to :func:`hf_analyst.scanner.scan_cache` when the root is actually
    an HF hub cache.  Fills a single-entry ``scan.roots`` and tags every model
    with ``root_id``/``root_kind``/``layout``.  ``progress(done, total, msg)``
    is called per model when provided (``scan_roots`` calls it per root
    instead, so it passes ``progress=None`` here).
    """
    t0 = time.perf_counter()
    started = datetime.now(timezone.utc)
    k = _coerce_kind(kind)
    root = _abs_path(root_path)
    scan = CacheScan(cache_root=root, source=source or k.value)

    def finish(s: CacheScan) -> CacheScan:
        s.scanned_at = started
        s.duration_s = time.perf_counter() - t0
        return s

    try:
        table = mounts if mounts is not None else read_mounts()
        scan.warnings.extend(table.warnings)
        info = probe_cache_root(root, table)
        scan.real_root = info.real_path
        scan.mount = info.mount
        scan.read_only = info.read_only
        scan.warnings.extend(info.problems)

        rid = root_id or root_id_for(k, root)
        root_entry = ModelRoot(
            id=rid,
            kind=k,
            path=root,
            source=scan.source,
            enabled=True,
            exists=bool(info.exists),
            real_path=scan.real_root,
            layout=LayoutKind.UNKNOWN,
            read_only=scan.read_only,
            mount=scan.mount,
            problems=[p for p in info.problems if "does not exist" not in p],
        )
        scan.roots = [root_entry]

        if not info.exists:
            root_entry.problems.append(f"root does not exist: {root}")
            return finish(scan)

        # req. 2 — HF-style detection first: delegate to the HF scanner
        if detect_layout(root) is LayoutKind.HF_HUB:
            hf_scan = scan_cache(root, config=config, mounts=table, root_id=rid, root_kind=k)
            if source:
                hf_scan.source = source
                if hf_scan.roots:
                    hf_scan.roots[0].source = source
            return finish(hf_scan)

        enumeration_warnings: list[str] = []
        model_dirs = folder_model_dirs(root, warnings=enumeration_warnings, cancel=cancel)
        for msg in enumeration_warnings:
            if msg not in scan.warnings:
                scan.warnings.append(msg)

        cfg = config if config is not None else Config()
        root_real = scan.real_root or root
        entries: list[tuple[ModelEntry, dict[tuple[int, int], int]]] = []
        total = len(model_dirs)

        for idx, (mdir, org, name, layout) in enumerate(model_dirs):
            if cancel is not None:
                cancel.raise_if_cancelled()
            if progress is not None:
                try:
                    progress(idx, total, f"scanning {org + '/' + name if org else name}")
                except Exception:  # pragma: no cover - progress must not break a scan
                    logger.debug("progress callback failed", exc_info=True)
            try:
                entry, sizes = _scan_one_folder_model(
                    mdir, org, name, layout,
                    root_real=root_real, rid=rid, kind=k, table=table,
                    cfg=cfg, cancel=cancel,
                )
            except Cancelled:
                raise
            except Exception as exc:  # one bad model must not sink the scan
                logger.exception("folder model scan failed for %s", mdir)
                reason = f"{type(exc).__name__}: {exc}"
                msg = f"model scan failed {mdir}: {reason}"
                if msg not in scan.warnings:
                    scan.warnings.append(msg)
                entry = _stub_model(mdir, org, name, layout, rid, k, table, root_real, reason)
                sizes = {}
            entries.append((entry, sizes))
            scan.models.append(entry)

        # req. 7 — cross-model sharing by real-file identity
        refcount: dict[tuple[int, int], int] = {}
        unique_sizes: dict[tuple[int, int], int] = {}
        for _entry, sizes in entries:
            for key, size in sizes.items():
                refcount[key] = refcount.get(key, 0) + 1
                unique_sizes[key] = size
        for entry, sizes in entries:
            entry.size_shared = sum(
                size for key, size in sizes.items() if refcount.get(key, 0) > 1
            )
        scan.total_unique_bytes = sum(unique_sizes.values())
        scan.total_logical_bytes = sum(m.size_logical for m in scan.models)
        scan.models.sort(key=lambda m: ((m.repo_id or "").lower(), str(m.path)))

        root_entry.layout = detect_folder_layout(root)
        root_entry.model_count = len(scan.models)
        root_entry.total_unique_bytes = scan.total_unique_bytes
        root_entry.total_logical_bytes = scan.total_logical_bytes
        root_entry.warnings = list(scan.warnings)
        return finish(scan)
    except Cancelled:
        raise
    except Exception as exc:
        logger.exception("unexpected error during folder scan")
        scan.warnings.append(f"scan aborted by unexpected error: {type(exc).__name__}: {exc}")
        if scan.roots:
            scan.roots[0].problems.append(f"scan failed: {type(exc).__name__}: {exc}")
        return finish(scan)
