"""Multi-root discovery, layout detection & validation (SP-11).

First-class vocabulary for *several independent cache trees*: the primary
Hugging Face cache, Unsloth Studio / Desktop model storage, LM Studio model
storage, user-added external HF-style caches and arbitrary model-storage
folders.  Pure stdlib — no Qt, no ``huggingface_hub`` — and never-raising:
every ``stat`` / ``scandir`` / JSON / sqlite access is wrapped and problems are
recorded on the :class:`~hf_analyst.models.ModelRoot` instead of raised.

Rules of this module (subplans/SP-11):

* deterministic discovery order: primary HF → Unsloth (models + studio HF
  cache + studio.db) → LM Studio → user ``extra_roots`` in config order;
* dedupe by ``normcase(realpath)``, first root wins and the kept root records
  ``"also detected as <kind> (<source>)"``; nested roots are kept but flagged;
* precedence inside each kind: explicit config override > env > app settings
  > default (primary HF keeps :func:`scanner.discover_cache_root` priority);
* explicit overrides and user extra roots are always present (even when the
  path is missing, so the user sees the broken entry); auto-detected default
  locations only when the directory exists;
* ``~/.lmstudio/hub/models`` is *never* auto-scanned (virtual metadata only).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from pathlib import Path

from .config import EXTRA_ROOT_KINDS, Config
from .models import (
    LayoutKind,
    ModelRoot,
    RootKind,
    group_models_by_root,
    models_in_root,
    root_for_model,
)
from .scanner import discover_cache_root, probe_cache_root

__all__ = [
    # re-exported vocabulary / helpers (canonical home: models.py)
    "RootKind",
    "LayoutKind",
    "ModelRoot",
    "root_for_model",
    "models_in_root",
    "group_models_by_root",
    # SP-11 discovery & validation
    "discover_roots",
    "detect_layout",
    "root_id_for",
    "make_root",
    "normalize_root_path",
    "validate_root",
    "validate_roots",
    "read_lmstudio_settings",
    "probe_studio_db",
    "add_user_roots",
]

logger = logging.getLogger(__name__)

_MODELS_PREFIX = "models--"


# --------------------------------------------------------------------------- #
# small path helpers (never-raising)
# --------------------------------------------------------------------------- #
def _expand_user(value: str, home: Path | None = None) -> str:
    """Expand a leading ``~`` against ``home`` when given, else the real home."""
    v = str(value)
    if home is not None and (v == "~" or v.startswith("~/") or v.startswith("~\\")):
        if v == "~":
            return str(home)
        return str(Path(home) / v[2:])
    try:
        return os.path.expanduser(v)
    except (OSError, RuntimeError, ValueError):  # pragma: no cover - rare
        return v


def _abs_with_home(value, home: Path | None = None) -> Path:
    """Expand ``~`` (relative to ``home`` when provided) and make absolute."""
    try:
        s = os.fspath(value)
    except TypeError:
        s = str(value)
    if isinstance(s, bytes):  # pragma: no cover - defensive
        s = s.decode("utf-8", "surrogateescape")
    s = _expand_user(s, home)
    try:
        return Path(os.path.abspath(s))
    except (OSError, ValueError, RuntimeError):  # pragma: no cover - defensive
        return Path(s)


def _abs_lenient(value) -> Path:
    return _abs_with_home(value, None)


def _resolve_lenient(path: Path) -> Path:
    """``realpath`` without raising (symlink loops / missing paths tolerated)."""
    try:
        return Path(os.path.realpath(str(path)))
    except (OSError, ValueError, RuntimeError):  # pragma: no cover - defensive
        return _abs_lenient(path)


def _canonical_key(path: Path | None) -> str | None:
    """Dedupe key: ``normcase(realpath)`` for existing paths, abspath otherwise."""
    if path is None:
        return None
    try:
        exists = path.exists()
    except (OSError, ValueError, RuntimeError):
        exists = False
    p = _resolve_lenient(path) if exists else _abs_lenient(path)
    try:
        return os.path.normcase(str(p))
    except (OSError, ValueError):  # pragma: no cover - defensive
        return str(p)


def _resolve_home(home) -> tuple[Path, list[str]]:
    """Resolve the home seam; guard ``Path.home()`` failures (req. 11)."""
    warnings: list[str] = []
    if home is not None:
        return _abs_with_home(home, None), warnings
    try:
        return Path.home(), warnings
    except (OSError, RuntimeError, KeyError) as exc:
        warnings.append(f"cannot determine home directory ({exc}); using current directory")
        try:
            return Path(os.path.abspath(".")), warnings
        except (OSError, ValueError):  # pragma: no cover - defensive
            return Path("."), warnings


# --------------------------------------------------------------------------- #
# req. 8 — deterministic root ids
# --------------------------------------------------------------------------- #
def root_id_for(kind, path) -> str:
    """Deterministic, path-based id: ``<kind>:<sha1(normcase(abs_path))[:10]>``.

    The path is absolutised (``~`` expanded) but never ``resolve()``d, so the
    same kind + path yields the same id across runs/rescans and different
    paths yield different ids.  Never raises on odd paths.
    """
    k = kind if isinstance(kind, RootKind) else RootKind(str(kind))
    p = _abs_lenient(path)
    try:
        norm = os.path.normcase(str(p))
    except (OSError, ValueError):  # pragma: no cover - defensive
        norm = str(p)
    digest = hashlib.sha1(norm.encode("utf-8", "surrogateescape")).hexdigest()[:10]
    return f"{k.value}:{digest}"


# --------------------------------------------------------------------------- #
# req. 9 — layout detection
# --------------------------------------------------------------------------- #
def detect_layout(path, *, max_entries: int = 256) -> LayoutKind:
    """One permission-safe ``scandir``: HF hub or unknown (folder resolved later).

    Returns :attr:`LayoutKind.HF_HUB` as soon as a ``models--*`` directory or a
    ``blobs/`` directory is seen; otherwise :attr:`LayoutKind.UNKNOWN` (the
    folder sub-layout is resolved per model by SP-12).  Missing / unreadable
    paths and errors are ``UNKNOWN``; never raises; stops early after the first
    match or ``max_entries`` entries.
    """
    try:
        p = Path(path)
        if not p.is_dir():
            return LayoutKind.UNKNOWN
    except (OSError, ValueError, RuntimeError, TypeError):
        return LayoutKind.UNKNOWN
    try:
        scanner = os.scandir(p)
    except (OSError, ValueError, RuntimeError):
        return LayoutKind.UNKNOWN
    count = 0
    try:
        with scanner:
            while count < max_entries:
                try:
                    entry = next(scanner)
                except StopIteration:
                    break
                except OSError:
                    return LayoutKind.UNKNOWN
                count += 1
                try:
                    name = entry.name
                    if name.startswith(_MODELS_PREFIX) or name == "blobs":
                        if entry.is_dir():
                            return LayoutKind.HF_HUB
                except OSError:
                    continue
    except (OSError, ValueError, RuntimeError):  # pragma: no cover - defensive
        return LayoutKind.UNKNOWN
    return LayoutKind.UNKNOWN


# --------------------------------------------------------------------------- #
# req. 10 — path normalisation
# --------------------------------------------------------------------------- #
def normalize_root_path(value) -> Path:
    """Expand ``~``, absolutise, never resolve symlinks.

    If ``value/hub`` is a directory containing ``models--*`` or ``blobs/``,
    returns ``value/hub`` — so users may add either ``~/.cache/huggingface``
    or ``.../hub`` and get the same root.
    """
    p = _abs_lenient(value)
    try:
        hub = p / "hub"
        if hub.is_dir() and detect_layout(hub) is LayoutKind.HF_HUB:
            return hub
    except (OSError, ValueError, RuntimeError):
        pass
    return p


# --------------------------------------------------------------------------- #
# req. 12 — root construction
# --------------------------------------------------------------------------- #
def make_root(
    kind,
    path,
    *,
    label: str = "",
    source: str = "user",
    enabled: bool = True,
    user_defined: bool = False,
    env=None,
    home=None,
    mounts=None,
) -> ModelRoot:
    """Build a filled :class:`ModelRoot` for ``kind`` + ``path``.

    Fills id, existence, real path, layout and problems; mount/read-only come
    from ``mounts`` (a :class:`scanner.MountTable`) when provided.  Used by
    discovery, the UI (SP-14) and tests.  Never raises.
    """
    k = kind if isinstance(kind, RootKind) else RootKind(str(kind))
    if path is None or (isinstance(path, str) and not path.strip()):
        root = ModelRoot(
            id="", kind=k, path=None, label=label, source=source,
            enabled=bool(enabled), user_defined=bool(user_defined),
        )
        root.problems.append("path is not set")
        return root

    p = _abs_with_home(path, home)
    root = ModelRoot(
        id=root_id_for(k, p),
        kind=k,
        path=p,
        label=label,
        source=source,
        enabled=bool(enabled),
        user_defined=bool(user_defined),
    )

    try:
        root.exists = p.exists()
    except (OSError, ValueError, RuntimeError) as exc:
        root.exists = False
        root.problems.append(f"cannot stat path: {exc}")

    root.real_path = _resolve_lenient(p) if root.exists else p

    if not root.exists:
        root.problems.append("path does not exist")
    else:
        try:
            is_dir = p.is_dir()
        except (OSError, ValueError, RuntimeError) as exc:
            is_dir = False
            root.problems.append(f"cannot stat path: {exc}")
        if not is_dir:
            if not root.problems:
                root.problems.append("path is not a directory")
        else:
            try:
                if not os.access(p, os.R_OK | os.X_OK):
                    root.problems.append("path is not readable")
            except OSError:  # pragma: no cover - os.access rarely raises
                pass

    root.layout = detect_layout(p)

    if mounts is not None:
        try:
            root.mount = mounts.for_path(p)
            root.read_only = bool(mounts.is_read_only(p))
        except (OSError, ValueError, RuntimeError) as exc:
            root.problems.append(f"cannot determine mount: {exc}")
    return root


# --------------------------------------------------------------------------- #
# app-settings probes (LM Studio settings.json, Unsloth studio.db)
# --------------------------------------------------------------------------- #
def read_lmstudio_settings(home) -> Path | None:
    """Read ``<home>/.lmstudio/settings.json`` → ``downloadsFolder`` (or None).

    Reads with ``utf-8-sig`` (LM Studio may write a UTF-8 BOM); any corrupt /
    unreadable / non-string value is tolerated and yields ``None``.  Only an
    absolute path (after ``~`` expansion) is accepted.
    """
    home_path = Path(home) if home is not None else Path(".")
    settings = home_path / ".lmstudio" / "settings.json"
    try:
        text = settings.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    folder = data.get("downloadsFolder")
    if not isinstance(folder, str) or not folder.strip():
        return None
    expanded = _expand_user(folder.strip(), home_path)
    try:
        if not os.path.isabs(expanded):
            return None
        return Path(os.path.abspath(expanded))
    except (OSError, ValueError):  # pragma: no cover - defensive
        return None


def _pick_key_value_columns(cols: list[str]) -> tuple[int | None, int | None]:
    """Heuristically locate the key/value columns of ``app_settings``."""
    key_names = {"key", "name", "setting", "setting_key", "k"}
    val_names = {"value", "val", "setting_value", "data", "v"}
    lower = [c.lower() for c in cols]
    ki: int | None = None
    vi: int | None = None
    for i, c in enumerate(lower):
        if ki is None and (c in key_names or "key" in c):
            ki = i
    for i, c in enumerate(lower):
        if vi is None and (c in val_names or "value" in c):
            vi = i
    if ki is not None and vi is not None and ki != vi:
        return ki, vi
    if len(cols) == 2:
        return 0, 1
    return None, None


def _decode_setting_value(value):
    """Decode JSON-quoted strings / lists stored as TEXT in ``app_settings``."""
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode("utf-8", "replace")
        except (ValueError, TypeError):  # pragma: no cover - defensive
            return value
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in ('"', "[", "{"):
            try:
                return json.loads(s)
            except (ValueError, TypeError):
                return value
    return value


def _query_app_settings(db: Path, uri_suffix: str) -> tuple[list[str], list[tuple]]:
    conn = sqlite3.connect(f"{db.as_uri()}?{uri_suffix}", uri=True, timeout=1.0)
    try:
        cur = conn.execute("SELECT * FROM app_settings")
        cols = [str(d[0]) for d in (cur.description or [])]
        rows = list(cur.fetchall())
        return cols, rows
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover - defensive
            pass


def probe_studio_db(studio_root) -> list[tuple[str, object]]:
    """Best-effort read-only probe of ``<studio_root>/studio.db`` app_settings.

    Opens with sqlite URI ``mode=ro`` (timeout ≤ 1 s) and retries with
    ``immutable=1`` when the database is locked by a running Unsloth Studio.
    Returns ``[(key, decoded_value), ...]``; any sqlite/OS/parse error is
    swallowed (debug log only) and yields ``[]``.
    """
    out: list[tuple[str, object]] = []
    try:
        db = Path(studio_root) / "studio.db"
        if not db.is_file():
            return out
    except (OSError, ValueError, RuntimeError, TypeError):
        return out
    try:
        cols, rows = _query_app_settings(db, "mode=ro")
    except sqlite3.OperationalError as exc:
        try:
            cols, rows = _query_app_settings(db, "mode=ro&immutable=1")
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc2:
            logger.debug("studio.db probe skipped (%s): %s / %s", db, exc, exc2)
            return out
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        logger.debug("studio.db probe skipped (%s): %s", db, exc)
        return out
    ki, vi = _pick_key_value_columns(cols)
    if ki is None or vi is None:
        return out
    for row in rows:
        try:
            key = row[ki]
            val = row[vi]
        except (IndexError, TypeError):
            continue
        if not isinstance(key, str):
            continue
        out.append((key, _decode_setting_value(val)))
    return out


def _strings_from(value) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [x for x in value if isinstance(x, str) and x.strip()]
    return []


def _studio_db_candidates(studio_root: Path, home: Path, mounts) -> list[ModelRoot]:
    """ModelRoot candidates discovered through ``studio.db`` (best-effort)."""
    out: list[ModelRoot] = []
    for key, value in probe_studio_db(studio_root):
        lkey = key.lower()
        if lkey == "hugging_face_cache_home":
            for s in _strings_from(value):
                expanded = _expand_user(s.strip(), home)
                try:
                    if not os.path.isabs(expanded):
                        continue
                    raw = Path(os.path.abspath(expanded))
                    hub = raw / "hub"
                    if hub.is_dir():
                        cand = hub
                    elif detect_layout(raw) is LayoutKind.HF_HUB:
                        cand = raw
                    else:
                        continue
                except (OSError, ValueError, RuntimeError):
                    continue
                root = make_root(
                    RootKind.UNSLOTH, cand, label="Unsloth Studio HF cache",
                    source="studio:db", mounts=mounts,
                )
                root.layout = LayoutKind.HF_HUB
                out.append(root)
        elif "model" in lkey:
            for s in _strings_from(value):
                expanded = _expand_user(s.strip(), home)
                try:
                    if not os.path.isabs(expanded):
                        continue
                    cand = Path(os.path.abspath(expanded))
                    if not cand.is_dir():
                        continue
                except (OSError, ValueError, RuntimeError):
                    continue
                out.append(make_root(RootKind.UNSLOTH, cand, source="studio:db", mounts=mounts))
    return out


# --------------------------------------------------------------------------- #
# per-kind detectors
# --------------------------------------------------------------------------- #
def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except (OSError, ValueError, RuntimeError):
        return False


def _studio_root(env, home: Path) -> Path:
    """Resolve the Unsloth Studio root from env or the home seam."""
    for var in ("UNSLOTH_STUDIO_HOME", "STUDIO_HOME"):
        value = env.get(var)
        if value and str(value).strip():
            return _abs_with_home(str(value).strip(), home)
    value = env.get("UNSLOTH_HOME")
    if value and str(value).strip():
        return _abs_with_home(str(value).strip(), home) / "studio"
    return home / ".unsloth" / "studio"


def _unsloth_candidates(config, env, home: Path, mounts) -> list[ModelRoot]:
    out: list[ModelRoot] = []
    studio_root = _studio_root(env, home)

    override = getattr(config, "unsloth_models_path", None)
    if override and str(override).strip():
        p = _abs_with_home(str(override).strip(), home)
        out.append(make_root(
            RootKind.UNSLOTH, p, label="Unsloth Studio models",
            source="override:unsloth_models_path", user_defined=True, mounts=mounts,
        ))
    else:
        env_var = None
        for var in ("UNSLOTH_STUDIO_HOME", "STUDIO_HOME", "UNSLOTH_HOME"):
            value = env.get(var)
            if value and str(value).strip():
                env_var = var
                break
        if env_var is not None:
            out.append(make_root(
                RootKind.UNSLOTH, studio_root / "models",
                label="Unsloth Studio models", source=f"env:{env_var}", mounts=mounts,
            ))
        else:
            default_models = home / ".unsloth" / "studio" / "models"
            if _is_dir(default_models):
                out.append(make_root(
                    RootKind.UNSLOTH, default_models,
                    label="Unsloth Studio models", source="default", mounts=mounts,
                ))

    # Portable / studio HF cache: <studio_root>/cache/huggingface/hub
    cache_hub = studio_root / "cache" / "huggingface" / "hub"
    if _is_dir(cache_hub):
        root = make_root(
            RootKind.UNSLOTH, cache_hub, label="Unsloth Studio HF cache",
            source="studio:cache", mounts=mounts,
        )
        root.layout = LayoutKind.HF_HUB
        out.append(root)

    # Best-effort studio.db probe (read-only, silently skipped on failure)
    try:
        out.extend(_studio_db_candidates(studio_root, home, mounts))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:  # pragma: no cover
        logger.debug("studio.db candidate probe failed: %s", exc)
    return out


def _lmstudio_candidates(config, home: Path, mounts) -> list[ModelRoot]:
    out: list[ModelRoot] = []
    override = getattr(config, "lmstudio_models_path", None)
    if override and str(override).strip():
        p = _abs_with_home(str(override).strip(), home)
        out.append(make_root(
            RootKind.LMSTUDIO, p, label="LM Studio models",
            source="override:lmstudio_models_path", user_defined=True, mounts=mounts,
        ))
        return out

    settings_dir = read_lmstudio_settings(home)
    if settings_dir is not None:
        out.append(make_root(
            RootKind.LMSTUDIO, settings_dir, label="LM Studio models",
            source="lmstudio:settings", mounts=mounts,
        ))

    defaults = (
        (home / ".lmstudio" / "models", "default"),
        (home / ".cache" / "lm-studio" / "models", "legacy"),
        (home / ".var" / "app" / "ai.lmstudio.lm-studio" / ".lmstudio" / "models", "flatpak"),
    )
    for path, source in defaults:
        if _is_dir(path):
            out.append(make_root(
                RootKind.LMSTUDIO, path, label="LM Studio models",
                source=source, mounts=mounts,
            ))
    # NOTE: ~/.lmstudio/hub/models holds virtual metadata only — never added.
    return out


def _extra_candidates(config, home: Path, mounts) -> list[ModelRoot]:
    out: list[ModelRoot] = []
    entries = getattr(config, "extra_roots", None) or []
    if not isinstance(entries, (list, tuple)):
        return out
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kind_raw = entry.get("kind")
        try:
            kind = kind_raw if isinstance(kind_raw, RootKind) else RootKind(str(kind_raw))
        except (ValueError, TypeError):
            continue
        if kind.value not in EXTRA_ROOT_KINDS:
            continue
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        p = normalize_root_path(_abs_with_home(raw_path.strip(), home))
        label = entry.get("label") if isinstance(entry.get("label"), str) else ""
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            enabled = True
        root = make_root(
            kind, p, label=label, source="user", enabled=enabled,
            user_defined=True, mounts=mounts,
        )
        if kind is RootKind.HF_CACHE_EXTERNAL:
            root.layout = LayoutKind.HF_HUB
        out.append(root)
    return out


def _primary_candidate(config, env, home: Path, mounts, warnings_out: list[str]) -> ModelRoot:
    """Primary HF root: always present, even when missing (empty-state contract)."""
    try:
        path, rule = discover_cache_root(config, env)
    except (OSError, ValueError, RuntimeError) as exc:
        path, rule = home / ".cache" / "huggingface" / "hub", "default"
        warnings_out.append(f"cache root discovery failed ({exc}); using default")
    if rule == "default":
        # Apply the home seam to the default rule (discover_cache_root uses
        # the process home internally).
        path = home / ".cache" / "huggingface" / "hub"
    elif rule == "config_override" and config is not None:
        override = getattr(config, "cache_root_override", None)
        if override and str(override).strip().startswith("~"):
            path = _abs_with_home(str(override).strip(), home)
    root = make_root(
        RootKind.HF_CACHE, path, label="Hugging Face cache",
        source=rule, mounts=mounts,
    )
    root.layout = LayoutKind.HF_HUB
    if mounts is None:
        # Lazily fill mount / read-only facts via probe_cache_root (one
        # non-recursive scandir + one /proc/mounts read) when no table was given.
        try:
            info = probe_cache_root(path)
            root.mount = info.mount
            root.read_only = bool(info.read_only)
            if info.exists:
                root.exists = True
                if info.real_path is not None:
                    root.real_path = info.real_path
        except (OSError, ValueError, RuntimeError):  # pragma: no cover - defensive
            pass
    return root


# --------------------------------------------------------------------------- #
# req. 11 + 13 — discovery, dedupe, precedence, nesting
# --------------------------------------------------------------------------- #
def _annotate_nested(roots: list[ModelRoot]) -> None:
    """Flag nested roots on both sides (kept, never dropped)."""
    keys = [(_canonical_key(r.path), r) for r in roots]
    for i, (ci, ri) in enumerate(keys):
        if ci is None:
            continue
        for j, (cj, rj) in enumerate(keys):
            if i == j or cj is None or ci == cj:
                continue
            try:
                nested = Path(ci).is_relative_to(Path(cj))
            except (OSError, ValueError):
                nested = False
            if not nested:
                continue
            msg_in = f"nested inside {rj.display_name} ({rj.path})"
            if msg_in not in ri.warnings:
                ri.warnings.append(msg_in)
            msg_out = f"has a root nested inside it: {ri.display_name} ({ri.path})"
            if msg_out not in rj.warnings:
                rj.warnings.append(msg_out)


def discover_roots(config=None, env=None, *, home=None, mounts=None) -> list[ModelRoot]:
    """Discover every cache tree deterministically (SP-11 req. 11 + 13).

    Order: **primary HF** (always present) → **Unsloth** (models, studio HF
    cache, studio.db) → **LM Studio** (settings, default, legacy, flatpak) →
    **user ``extra_roots``** in config order.  ``env`` defaults to
    ``os.environ``; ``home`` defaults to ``Path.home()`` (test seam; a failing
    home lookup falls back to the current directory with a warning).

    ``config.auto_roots is False`` drops auto-detected non-primary roots while
    keeping the primary root, explicit overrides and user extra roots.
    ``config.disabled_root_ids`` marks matching roots ``enabled=False``.
    Duplicates (same ``normcase(realpath)``) are dropped, first root wins and
    the kept root records ``"also detected as <kind> (<source>)"``.  Never
    raises.
    """
    cfg = config if config is not None else Config()
    env_map = os.environ if env is None else env
    home_path, home_warnings = _resolve_home(home)

    try:
        primary = _primary_candidate(cfg, env_map, home_path, mounts, home_warnings)
        candidates: list[ModelRoot] = [primary]
        candidates.extend(_unsloth_candidates(cfg, env_map, home_path, mounts))
        candidates.extend(_lmstudio_candidates(cfg, home_path, mounts))
        candidates.extend(_extra_candidates(cfg, home_path, mounts))
    except Exception as exc:  # never raise from discovery
        logger.exception("root discovery failed")
        fallback = ModelRoot(
            id=root_id_for(RootKind.HF_CACHE, home_path / ".cache" / "huggingface" / "hub"),
            kind=RootKind.HF_CACHE,
            path=home_path / ".cache" / "huggingface" / "hub",
            label="Hugging Face cache",
            source="default",
            layout=LayoutKind.HF_HUB,
            problems=[f"discovery failed: {type(exc).__name__}: {exc}"],
        )
        return [fallback]

    if getattr(cfg, "auto_roots", True) is False:
        # auto_roots=False: keep primary + user-defined roots (overrides and
        # extra_roots); drop env/settings/default/studio.db auto roots.
        candidates = [candidates[0]] + [r for r in candidates[1:] if r.user_defined]

    # Dedupe by canonical path — first wins, kept root records the other.
    deduped: list[ModelRoot] = []
    seen: dict[str, ModelRoot] = {}
    for root in candidates:
        key = _canonical_key(root.path)
        if key is not None and key in seen:
            kept = seen[key]
            note = f"also detected as {root.kind.value} ({root.source})"
            if note not in kept.warnings:
                kept.warnings.append(note)
            continue
        if key is not None:
            seen[key] = root
        deduped.append(root)

    _annotate_nested(deduped)

    disabled = {
        x for x in (getattr(cfg, "disabled_root_ids", None) or [])
        if isinstance(x, str)
    }
    for root in deduped:
        if root.id in disabled:
            root.enabled = False

    if home_warnings and deduped:
        for w in home_warnings:
            if w not in deduped[0].warnings:
                deduped[0].warnings.append(w)
    return deduped


def add_user_roots(roots, specs, *, source="cli", mounts=None, home=None) -> list[ModelRoot]:
    """Append user-supplied roots ``(kind, path)`` specs to ``roots`` in place.

    Used by the CLI ``--root KIND:PATH`` flag (SP-15 req. 2): each spec is
    normalised with :func:`normalize_root_path` (so ``.../huggingface`` becomes
    ``.../huggingface/hub`` when it looks like a hub) and built with
    :func:`make_root` (``user_defined=True``, ``source``).  A spec whose
    canonical path already belongs to a root in ``roots`` is skipped and the
    kept root records ``"also detected as <kind> (<source>)"`` (same rule as
    discovery).  Nesting is re-annotated on all roots afterwards.  Never raises;
    returns the same list.
    """
    out = roots if isinstance(roots, list) else list(roots or ())
    added = False
    for spec in specs or ():
        try:
            kind_raw, path_raw = spec
            kind = kind_raw if isinstance(kind_raw, RootKind) else RootKind(str(kind_raw))
        except (ValueError, TypeError):
            continue
        if not isinstance(path_raw, (str, os.PathLike)) or not str(path_raw).strip():
            continue
        try:
            path = normalize_root_path(_abs_with_home(str(path_raw).strip(), home))
            root = make_root(
                kind, path, label="", source=source, user_defined=True,
                mounts=mounts, home=home,
            )
        except (OSError, ValueError, RuntimeError, TypeError):  # pragma: no cover - defensive
            continue
        if kind is RootKind.HF_CACHE_EXTERNAL:
            root.layout = LayoutKind.HF_HUB
        key = _canonical_key(root.path)
        kept = None
        if key is not None:
            for existing in out:
                if _canonical_key(existing.path) == key:
                    kept = existing
                    break
        if kept is not None:
            note = f"also detected as {kind.value} ({source})"
            if note not in kept.warnings:
                kept.warnings.append(note)
            continue
        out.append(root)
        added = True
    if added:
        _annotate_nested(out)
    return out


# --------------------------------------------------------------------------- #
# req. 14 — validation helpers (config dialog / RootsDialog)
# --------------------------------------------------------------------------- #
def validate_root(root: ModelRoot) -> list[str]:
    """Human-readable problems for one root (missing, not a dir, unreadable)."""
    issues: list[str] = []
    name = root.display_name
    p = root.path
    if p is None:
        return [f"{name}: no path configured"]
    try:
        exists = p.exists()
    except (OSError, ValueError, RuntimeError) as exc:
        return [f"{name}: cannot access {p}: {exc}"]
    if not exists:
        return [f"{name}: path does not exist: {p}"]
    try:
        if not p.is_dir():
            return [f"{name}: path is not a directory: {p}"]
    except (OSError, ValueError, RuntimeError) as exc:
        return [f"{name}: cannot access {p}: {exc}"]
    try:
        readable = os.access(p, os.R_OK | os.X_OK)
    except OSError:  # pragma: no cover - defensive
        readable = True
    if not readable:
        issues.append(f"{name}: path is not readable: {p}")
    return issues


def validate_roots(roots) -> list[str]:
    """Validate a whole root list: per-root checks + duplicate ids/paths + nesting."""
    roots = [r for r in (roots or []) if isinstance(r, ModelRoot)]
    issues: list[str] = []
    for root in roots:
        issues.extend(validate_root(root))

    seen_ids: set[str] = set()
    for root in roots:
        if not root.id:
            continue
        if root.id in seen_ids:
            issues.append(f"duplicate root id: {root.id}")
        seen_ids.add(root.id)

    seen_paths: set[str] = set()
    for root in roots:
        key = _canonical_key(root.path)
        if key is None:
            continue
        if key in seen_paths:
            issues.append(f"duplicate root path: {root.path}")
        seen_paths.add(key)

    for i, ri in enumerate(roots):
        ci = _canonical_key(ri.path)
        if ci is None:
            continue
        for j, rj in enumerate(roots):
            if i == j:
                continue
            cj = _canonical_key(rj.path)
            if cj is None or ci == cj:
                continue
            try:
                nested = Path(ci).is_relative_to(Path(cj))
            except (OSError, ValueError):
                nested = False
            if nested:
                issues.append(
                    f"root {ri.display_name} ({ri.path}) is nested inside "
                    f"{rj.display_name} ({rj.path})"
                )
    return issues
