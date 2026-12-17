"""Multi-root scan orchestrator (SP-12).

Composes the existing HF scanner (:func:`hf_analyst.scanner.scan_cache`) with
the folder-layout scanner (:func:`hf_analyst.folders.scan_models_folder`) over
every discovered cache tree, producing **one** :class:`CacheScan` whose models
carry ``root_id`` / ``root_kind`` / ``layout`` and whose ``roots`` list holds
the per-root facts (counts, totals, mount, read-only, warnings, problems).

Rules (subplans/SP-12, ADL-47):

* stdlib + headless ``hf_analyst`` modules only — no Qt, no third-party;
* never raises for IO/permission errors: a failing root becomes an empty scan
  plus a root problem + warning and the other roots are still scanned;
  ``Cancelled`` is the only exception that propagates;
* ``progress(done, total, "scanning <display_name>")`` is called once per root;
  cancellation is checked between roots (and inside folder scans per model);
* duplicates by ``normcase(str(real_path))`` are kept once (first root wins,
  the later root gets a warning and its count adjusted); nested roots are both
  kept with an ``overlapping roots`` warning;
* top-level backwards-compatible fields (``cache_root``, ``real_root``,
  ``mount``, ``read_only``, ``source``) mirror the primary root: the first
  ``HF_CACHE`` root, else the first enabled root, else ``None``/``""``.
"""
from __future__ import annotations

import logging
import os
from dataclasses import replace
from pathlib import Path

from .config import Config
from .folders import scan_models_folder
from .models import (
    CacheScan,
    Cancelled,
    LayoutKind,
    ModelRoot,
    RootKind,
    root_for_model,
)
from .roots import discover_roots
from .scanner import MountTable, read_mounts, scan_cache

__all__ = [
    "scan_roots",
    "merge_root_scans",
    "root_for_model",
]

logger = logging.getLogger(__name__)


def _dup_key(model) -> str | None:
    target = model.real_path if getattr(model, "real_path", None) is not None else getattr(model, "path", None)
    if target is None:
        return None
    try:
        return os.path.normcase(str(target))
    except (OSError, ValueError):  # pragma: no cover - defensive
        return str(target)


def _root_kind(root: ModelRoot) -> RootKind:
    kind = getattr(root, "kind", RootKind.HF_CACHE)
    if isinstance(kind, RootKind):
        return kind
    try:
        return RootKind(str(kind))
    except (ValueError, TypeError):
        return RootKind.HF_CACHE


def _paths_nested(a, b) -> bool:
    """True when one path is inside the other (component-wise)."""
    if a is None or b is None:
        return False
    try:
        pa = Path(os.path.normcase(str(Path(a).resolve(strict=False))))
        pb = Path(os.path.normcase(str(Path(b).resolve(strict=False))))
    except (OSError, ValueError, RuntimeError):
        return False
    if pa == pb:
        return False
    try:
        return pa.is_relative_to(pb) or pb.is_relative_to(pa)
    except (OSError, ValueError):  # pragma: no cover - defensive
        return False


def _copy_facts(root: ModelRoot, scan: CacheScan) -> None:
    """Copy per-root scan facts back onto the :class:`ModelRoot` (req. 10)."""
    if scan.real_root is not None:
        root.real_path = scan.real_root
    if scan.mount is not None:
        root.mount = scan.mount
    root.read_only = bool(scan.read_only)
    if scan.roots:
        sub = scan.roots[0]
        if root.layout is not LayoutKind.HF_HUB and sub.layout is not LayoutKind.UNKNOWN:
            root.layout = sub.layout
        for problem in sub.problems:
            if problem not in root.problems:
                root.problems.append(problem)
        if not root.exists and sub.exists:
            root.exists = True
    root.model_count = len(scan.models)
    root.total_unique_bytes = int(scan.total_unique_bytes or 0)
    root.total_logical_bytes = int(scan.total_logical_bytes or 0)
    for warning in scan.warnings:
        if warning not in root.warnings:
            root.warnings.append(warning)


def _scan_one_root(
    root: ModelRoot,
    cfg: Config,
    table: MountTable,
    cancel,
) -> CacheScan:
    """Scan one root, never raising (except ``Cancelled``)."""
    if not root.enabled:
        if "disabled" not in root.warnings:
            root.warnings.append("disabled")
        root.model_count = 0
        root.total_unique_bytes = 0
        root.total_logical_bytes = 0
        return CacheScan(cache_root=root.path, source=root.source, warnings=["disabled"])

    path = root.path
    exists = False
    if path is not None:
        try:
            exists = Path(path).exists()
        except (OSError, ValueError, RuntimeError):
            exists = False
    root.exists = exists

    if path is None or not exists:
        msg = f"root does not exist: {path}"
        if msg not in root.problems:
            root.problems.append(msg)
        root.model_count = 0
        root.total_unique_bytes = 0
        root.total_logical_bytes = 0
        return CacheScan(cache_root=path, source=root.source, warnings=[msg])

    try:
        if _root_kind(root) is RootKind.HF_CACHE or root.layout is LayoutKind.HF_HUB:
            scan = scan_cache(
                path, config=cfg, mounts=table,
                root_id=root.id, root_kind=_root_kind(root),
            )
        else:
            scan = scan_models_folder(
                path, root_id=root.id, kind=_root_kind(root),
                config=cfg, mounts=table, cancel=cancel, source=root.source,
            )
    except Cancelled:
        raise
    except Exception as exc:
        logger.exception("root scan failed for %s", path)
        msg = f"root scan failed: {type(exc).__name__}: {exc}"
        if msg not in root.problems:
            root.problems.append(msg)
        return CacheScan(cache_root=path, source=root.source, warnings=[msg], roots=[])

    # Tag everything with the root identity (defensive — sub-scanners do it too)
    for model in scan.models:
        model.root_id = root.id
        model.root_kind = _root_kind(root)
        if root.layout is LayoutKind.HF_HUB:
            model.layout = LayoutKind.HF_HUB
    if scan.hub_blobs:
        scan.hub_blobs = [
            b if b.root_id == root.id else replace(b, root_id=root.id)
            for b in scan.hub_blobs
        ]
    return scan


def scan_roots(
    roots=None,
    *,
    config: Config | None = None,
    mounts: MountTable | None = None,
    progress=None,
    cancel=None,
) -> CacheScan:
    """Scan every root and merge into one :class:`CacheScan` (req. 10–11).

    ``roots=None`` discovers roots via :func:`discover_roots` (SP-11); a list
    of :class:`ModelRoot` is scanned as given.  One :class:`MountTable` is read
    once.  ``progress(done, total, "scanning <display_name>")`` is called once
    per root; ``cancel.raise_if_cancelled()`` is checked between roots (and
    folder scans check between models / every ~200 files).  Disabled roots
    appear in ``scan.roots`` with ``warnings=["disabled"]``; missing roots
    appear with a ``root does not exist: <path>`` problem and 0 models.  Never
    raises on IO/permission; ``Cancelled`` propagates.
    """
    cfg = config if config is not None else Config()
    if roots is None:
        root_list = list(discover_roots(cfg))
    else:
        root_list = [r for r in roots if isinstance(r, ModelRoot)]
    table = mounts if mounts is not None else read_mounts()

    root_scans: list[CacheScan] = []
    total = len(root_list)
    for index, root in enumerate(root_list):
        if cancel is not None:
            cancel.raise_if_cancelled()
        if progress is not None:
            try:
                progress(index, total, f"scanning {root.display_name}")
            except Exception:  # pragma: no cover - progress must not break a scan
                logger.debug("progress callback failed", exc_info=True)
        root_scan = _scan_one_root(root, cfg, table, cancel)
        _copy_facts(root, root_scan)
        root_scans.append(root_scan)

    return merge_root_scans(root_scans, root_list)


def merge_root_scans(root_scans: list[CacheScan], roots: list[ModelRoot]) -> CacheScan:
    """Pure merge of per-root scans into one multi-root :class:`CacheScan`.

    Concatenates models in root order, drops duplicates by
    ``normcase(str(real_path))`` (first root wins; the later root gets a
    ``duplicate model <repo_id> already in <root label>`` warning and its
    count/totals adjusted), sorts models by
    ``(root_index, repo_id.lower(), str(path))``, concatenates hub blobs, and
    selects the primary root's backwards-compatible top-level fields (first
    ``HF_CACHE`` root, else first enabled root, else ``None``/``""``).  Nested
    roots are both kept with an ``overlapping roots`` warning.
    """
    roots = [r for r in (roots or []) if isinstance(r, ModelRoot)]
    scans = list(root_scans or ())

    index_by_id: dict[str, int] = {}
    for i, r in enumerate(roots):
        if r.id:
            index_by_id.setdefault(r.id, i)

    models = []
    seen: dict[str, str] = {}
    warnings: list[str] = []
    hub_blobs = []

    for i, rscan in enumerate(scans):
        root = roots[i] if i < len(roots) else None
        label = root.display_name if root is not None else (
            str(rscan.cache_root) if rscan.cache_root is not None else "root"
        )
        for blob in rscan.hub_blobs:
            if root is not None and blob.root_id != root.id:
                blob = replace(blob, root_id=root.id)
            hub_blobs.append(blob)
        for model in rscan.models:
            key = _dup_key(model)
            if key is not None and key in seen:
                msg = f"duplicate model {model.repo_id} already in {seen[key]}"
                if msg not in warnings:
                    warnings.append(msg)
                if root is not None:
                    if msg not in root.warnings:
                        root.warnings.append(msg)
                    root.model_count = max(0, root.model_count - 1)
                    root.total_logical_bytes = max(
                        0, root.total_logical_bytes - int(model.size_logical or 0)
                    )
                    root.total_unique_bytes = max(
                        0,
                        root.total_unique_bytes
                        - max(0, int(model.size_logical or 0) - int(model.size_shared or 0)),
                    )
                continue
            if key is not None:
                seen[key] = label
            models.append(model)

    def sort_key(model):
        idx = index_by_id.get(getattr(model, "root_id", "") or "", len(roots))
        return (idx, (model.repo_id or "").lower(), str(model.path))

    models.sort(key=sort_key)

    # Nested / overlapping roots: keep both, warn once.
    for i in range(len(roots)):
        for j in range(i + 1, len(roots)):
            if _paths_nested(roots[i].path, roots[j].path):
                msg = (
                    f"overlapping roots: {roots[i].display_name} and "
                    f"{roots[j].display_name}"
                )
                if msg not in warnings:
                    warnings.append(msg)

    primary = next((r for r in roots if _root_kind(r) is RootKind.HF_CACHE), None)
    if primary is None:
        primary = next((r for r in roots if r.enabled), None)

    # Top-level warnings: per-root warnings prefixed with the root label.
    for root in roots:
        for warning in root.warnings:
            line = f"{root.display_name}: {warning}"
            if line not in warnings:
                warnings.append(line)
    for rscan in scans:
        for warning in rscan.warnings:
            if warning not in warnings:
                warnings.append(warning)

    scanned = [s.scanned_at for s in scans if s.scanned_at is not None]
    durations = [s.duration_s for s in scans if s.duration_s is not None]

    return CacheScan(
        cache_root=primary.path if primary is not None else None,
        real_root=primary.real_path if primary is not None else None,
        mount=primary.mount if primary is not None else None,
        models=models,
        hub_blobs=hub_blobs,
        total_unique_bytes=sum(int(r.total_unique_bytes or 0) for r in roots),
        total_logical_bytes=sum(int(m.size_logical or 0) for m in models),
        scanned_at=min(scanned) if scanned else None,
        duration_s=sum(durations) if durations else None,
        warnings=warnings,
        read_only=bool(primary.read_only) if primary is not None else False,
        source=primary.source if primary is not None else "",
        roots=list(roots),
    )
