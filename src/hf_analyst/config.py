"""XDG-compliant JSON configuration for HF Cache Analyst (SP-01).

File layout: ``$XDG_CONFIG_HOME/hf-cache-analyst/config.json`` (default
``~/.config/hf-cache-analyst/config.json``).  Pure stdlib — Qt must never be
imported here; window geometry/state travel as opaque base64 text and are only
converted by the UI layer (SP-06).

Design rules (subplans/SP-01 requirements 8–15):
- ``from_dict`` is forgiving: unknown keys are kept in ``.extra``, missing keys
  fall back to defaults, wrong-typed values fall back to defaults and record a
  human-readable warning in ``load_warnings``.
- ``load`` on a corrupt/non-JSON file renames it to ``config.json.bak-<ts>``
  and returns defaults with the reason recorded.
- ``save`` is atomic (tmp file + ``os.replace``) and raises ``ConfigWriteError``
  (an ``OSError``) instead of failing silently, so the UI can surface it.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field, fields as _dataclass_fields
from pathlib import Path
from typing import Any, Mapping

from .models import MoveStyle, StorageTier

__all__ = ["Config", "ConfigWriteError", "config_dir", "config_path", "CONFIG_VERSION", "EXTRA_ROOT_KINDS"]

CONFIG_VERSION = 1
_CONFIG_APP_DIR = "hf-cache-analyst"
_FILENAME = "config.json"
# Not persisted: bookkeeping fields the UI/scanner use at runtime.
_TRANSIENT = {"extra", "load_warnings"}
# SP-11: kinds allowed in ``extra_roots`` entries (the primary ``hf_cache`` is
# discovered, never user-added).
EXTRA_ROOT_KINDS = ("hf_cache_external", "unsloth", "lmstudio", "models_folder")


class ConfigWriteError(OSError):
    """Raised when the config file cannot be written (read-only FS, permissions...)."""


def _norm(value: str | os.PathLike[str]) -> Path:
    """Expand ``~`` and make absolute (against CWD); never resolve symlinks."""
    return Path(os.path.abspath(os.path.expanduser(str(value))))


# --------------------------------------------------------------------------- #
# Locations
# --------------------------------------------------------------------------- #
def config_dir() -> Path:
    """``$XDG_CONFIG_HOME/hf-cache-analyst`` (falls back to ``~/.config/...``)."""
    env = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if env and not os.path.isabs(env):  # XDG spec: relative value must be ignored
        env = ""
    base = Path(env) if env else Path.home() / ".config"
    return base / _CONFIG_APP_DIR


def config_path(directory: Path | None = None) -> Path:
    """Full path of the config file (``directory`` overrides, for tests)."""
    return (Path(directory) if directory is not None else config_dir()) / _FILENAME


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    """Persisted user settings.  Field names ARE the JSON keys."""

    version: int = CONFIG_VERSION
    cache_root_override: str | None = None
    hot_storage_path: str | None = None
    cold_storage_path: str | None = None
    last_custom_move_dir: str | None = None
    default_move_style: MoveStyle = MoveStyle.SYMLINK
    window_geometry: str | None = None  # opaque base64 (QByteArray), converted in SP-06
    window_state: str | None = None     # opaque base64 (QByteArray)
    column_widths: list[int] = field(default_factory=list)
    window_splitter_sizes: list[int] = field(default_factory=list)
    # SP-11 multi-root settings (appended; old config files keep working).
    unsloth_models_path: str | None = None   # explicit Unsloth models-folder override
    lmstudio_models_path: str | None = None  # explicit LM Studio models-folder override
    extra_roots: list[dict[str, Any]] = field(default_factory=list)
    auto_roots: bool = True                  # auto-detect Unsloth/LM Studio roots
    disabled_root_ids: list[str] = field(default_factory=list)

    # Runtime bookkeeping — never written to disk, excluded from equality.
    extra: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    load_warnings: list[str] = field(default_factory=list, compare=False, repr=False)

    # -- serialization -------------------------------------------------------- #
    def to_dict(self) -> dict[str, Any]:
        """JSON-ready dict; unknown ``extra`` keys are merged back in at top level."""
        data: dict[str, Any] = {}
        for f in _dataclass_fields(self):
            if f.name in _TRANSIENT:
                continue
            v = getattr(self, f.name)
            if isinstance(v, MoveStyle):
                v = v.value
            elif isinstance(v, list):
                v = [dict(x) if isinstance(x, dict) else x for x in v]
            data[f.name] = v
        data.update(self.extra)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Config":
        """Tolerant build: missing keys → defaults, wrong types → default + warning."""
        cfg = cls()
        warns: list[str] = []
        known = {f.name for f in _dataclass_fields(cls)} - _TRANSIENT

        def warn(key: str, got: Any) -> None:
            msg = f"config: ignoring invalid value for '{key}': {got!r}"
            warns.append(msg)

        for key, value in dict(data).items():
            if key not in known:
                cfg.extra[key] = value
                continue
            try:
                if key == "version":
                    cfg.version = _as_int(value, key, warn) or CONFIG_VERSION
                elif key in ("cache_root_override", "hot_storage_path",
                             "cold_storage_path", "last_custom_move_dir",
                             "window_geometry", "window_state",
                             "unsloth_models_path", "lmstudio_models_path"):
                    setattr(cfg, key, _as_optional_str(value))
                elif key == "auto_roots":
                    if isinstance(value, bool):
                        cfg.auto_roots = value
                    else:
                        warn(key, value)
                elif key == "extra_roots":
                    cfg.extra_roots = _as_extra_roots(value, warns)
                elif key == "disabled_root_ids":
                    cfg.disabled_root_ids = _as_str_list(value, key, warns)
                elif key == "default_move_style":
                    if isinstance(value, str):
                        try:
                            cfg.default_move_style = MoveStyle(value)
                        except ValueError:
                            warn(key, value)
                    else:
                        warn(key, value)
                elif key in ("column_widths", "window_splitter_sizes"):
                    setattr(cfg, key, _as_int_list(value, key, warns))
            except Exception as exc:  # never let one bad key kill the load
                warns.append(f"config: failed to read '{key}': {exc}")

        cfg.load_warnings = warns
        return cfg

    # -- load / save ---------------------------------------------------------- #
    @classmethod
    def load(cls, path: Path | str | None = None) -> "Config":
        """Load config (or defaults).  A corrupt file is backed up to ``*.bak-<ts>``."""
        p = Path(path) if path is not None else config_path()
        if not p.exists():
            return cls()
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as exc:
            cfg = cls()
            cfg.load_warnings = [f"config: cannot read {p}: {exc}"]
            return cfg
        try:
            data = json.loads(text)
        except (ValueError, UnicodeDecodeError):
            return cls._from_corrupt(p, "file is not valid JSON")
        if not isinstance(data, dict):
            return cls._from_corrupt(p, f"top-level JSON is {type(data).__name__}, expected object")
        return cls.from_dict(data)

    @classmethod
    def _from_corrupt(cls, p: Path, reason: str) -> "Config":
        cfg = cls()
        stamp = time.strftime("%Y%m%dT%H%M%S")
        bak = p.with_name(f"{p.name}.bak-{stamp}")
        try:
            os.replace(p, bak)  # rename away; keeps the bytes for forensics
            reason += f"; moved to {bak.name}"
        except OSError as exc:
            reason += f"; backup failed ({exc})"
        cfg.load_warnings = [f"config: {reason}"]
        return cfg

    def save(self, path: Path | str | None = None) -> None:
        """Atomic write: ``config.json.tmp`` in the same dir, then ``os.replace``.

        Raises :class:`ConfigWriteError` (an ``OSError``) on any failure so the
        UI can show it; the previous file stays untouched.
        """
        p = Path(path) if path is not None else config_path()
        tmp = p.with_name(p.name + ".tmp")
        try:
            p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            payload = json.dumps(self.to_dict(), indent=2, sort_keys=True)
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, p)
        except OSError as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            finally:
                raise ConfigWriteError(f"cannot save config to {p}: {exc}") from exc

    # -- validation ------------------------------------------------------------ #
    def validate(self) -> list[str]:
        """Human-readable problems with the current settings (empty = OK)."""
        issues: list[str] = []
        if not self.cache_root_override:
            issues.append(
                "cache root override is not set — falling back to env/"
                "~/.cache/huggingface/hub detection"
            )

        tiers = {}
        for key in ("hot_storage_path", "cold_storage_path", "last_custom_move_dir"):
            value = getattr(self, key)
            if not value:
                continue
            p = _norm(value)
            tiers[key] = p
            label = key.replace("_", " ")
            if not p.exists():
                issues.append(f"{label}: path does not exist: {p}")
                continue
            if not p.is_dir():
                issues.append(f"{label}: path is not a directory: {p}")
                continue
            if not os.access(p, os.W_OK):
                issues.append(f"{label}: path is not writable: {p}")

        hot = tiers.get("hot_storage_path")
        cold = tiers.get("cold_storage_path")
        if hot and cold:
            if hot == cold:
                issues.append(f"hot and cold storage paths are identical: {hot}")
            elif hot.is_relative_to(cold):
                issues.append(f"hot storage path is inside cold storage path: {hot}")
            elif cold.is_relative_to(hot):
                issues.append(f"cold storage path is inside hot storage path: {cold}")

        if self.default_move_style not in tuple(MoveStyle):
            issues.append(f"default move style is invalid: {self.default_move_style!r}")
        for key in ("column_widths", "window_splitter_sizes"):
            values = getattr(self, key)
            if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in values):
                issues.append(f"{key.replace('_', ' ')} contains invalid entries")

        # -- SP-11 multi-root settings (amber, non-fatal) ----------------------
        root_paths: list[tuple[str, Path]] = []  # (label, path) for duplicate/nested checks
        if self.cache_root_override:
            try:
                root_paths.append(("cache root override", _norm(self.cache_root_override)))
            except (OSError, ValueError):
                pass
        for key in ("unsloth_models_path", "lmstudio_models_path"):
            value = getattr(self, key)
            if not value:
                continue
            label = key.replace("_", " ")
            try:
                p = _norm(value)
            except (OSError, ValueError) as exc:
                issues.append(f"{label}: invalid path: {exc}")
                continue
            root_paths.append((label, p))
            _check_root_dir(label, p, issues)
        if not isinstance(self.extra_roots, list):
            issues.append("extra roots: invalid entries (expected a list)")
        else:
            for i, entry in enumerate(self.extra_roots):
                if not isinstance(entry, dict):
                    issues.append(f"extra roots[{i}]: invalid entry (expected an object)")
                    continue
                kind = entry.get("kind")
                if not isinstance(kind, str) or kind not in EXTRA_ROOT_KINDS:
                    issues.append(f"extra roots[{i}]: invalid kind: {kind!r}")
                raw_path = entry.get("path")
                if not isinstance(raw_path, str) or not raw_path.strip():
                    issues.append(f"extra roots[{i}]: missing path")
                    continue
                label = f"extra root ({kind})" if isinstance(kind, str) else f"extra root #{i}"
                try:
                    p = _norm(raw_path)
                except (OSError, ValueError) as exc:
                    issues.append(f"{label}: invalid path: {exc}")
                    continue
                root_paths.append((label, p))
                _check_root_dir(label, p, issues)
        for i in range(len(root_paths)):
            li, pi = root_paths[i]
            for j in range(i + 1, len(root_paths)):
                lj, pj = root_paths[j]
                try:
                    if pi == pj:
                        issues.append(f"duplicate root path: {li} and {lj} both point to {pi}")
                    elif pi.is_relative_to(pj):
                        issues.append(f"root path nested: {li} ({pi}) is inside {lj} ({pj})")
                    elif pj.is_relative_to(pi):
                        issues.append(f"root path nested: {lj} ({pj}) is inside {li} ({pi})")
                except (OSError, ValueError):
                    pass
        if not isinstance(self.disabled_root_ids, list):
            issues.append("disabled root ids: invalid entries (expected a list)")
        elif any(not isinstance(x, str) or not x.strip() for x in self.disabled_root_ids):
            issues.append("disabled root ids contains invalid entries")
        return issues

    # -- tier resolution -------------------------------------------------------- #
    def tier_for(self, path: str | os.PathLike[str]) -> StorageTier:
        """HOT / COLD / OTHER for ``path`` (longest-prefix match).

        Resolution order per SP-01 req. 13:
        1. The path as given (expanded + absolute; symlinks NOT resolved here —
           a link sitting inside Hot/Cold already counts).
        2. Its symlink-resolved target (Move & Symlink case: the cache-root link
           points into Hot or Cold storage → that tier).
        When both match different tiers, the deeper (longer) base wins; ties go
        to the path's own location.
        """
        candidates: list[Path] = [_norm(path)]
        try:
            resolved = candidates[0].resolve(strict=False)
        except OSError:
            resolved = None
        if resolved is not None and resolved != candidates[0]:
            candidates.append(resolved)

        bases: list[tuple[int, StorageTier]] = []  # (-depth, tier); deeper first
        for tier, value in (
            (StorageTier.HOT, self.hot_storage_path),
            (StorageTier.COLD, self.cold_storage_path),
        ):
            if value:
                bases.append((-len(_norm(value).parts), tier))

        best_key: int | None = None
        best_tier: StorageTier | None = None
        for cand in candidates:
            for neg_depth, tier in bases:
                base = _norm(self.hot_storage_path if tier is StorageTier.HOT else self.cold_storage_path)  # type: ignore[arg-type]
                if (cand == base or cand.is_relative_to(base)) and (best_key is None or neg_depth < best_key):
                    best_key, best_tier = neg_depth, tier
        return best_tier if best_tier is not None else StorageTier.OTHER

    # -- import / export ---------------------------------------------------------#
    def import_json(self, path: Path | str) -> list[str]:
        """Replace this config's contents from a JSON file; return warnings.

        Raises ``ValueError`` (leaving the current config untouched) when the
        file cannot be read or is not a JSON object.  The returned list holds
        the tolerant-parse warnings plus the result of :meth:`validate`.
        Does NOT touch the live config file — call :meth:`save` to persist.
        """
        p = Path(path)
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot read config from {p}: {exc}") from exc
        try:
            data = json.loads(text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"{p} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{p}: top-level JSON must be an object")

        new = Config.from_dict(data)
        # Replace in place so existing references see the change.
        for f in _dataclass_fields(self):
            setattr(self, f.name, getattr(new, f.name))
        return list(new.load_warnings) + self.validate()

    def export_json(self, path: Path | str) -> None:
        """Write pretty-printed JSON (indent=2, sort_keys) to ``path``.

        Never touches the live config file; persistence is ``save``'s job.
        """
        p = Path(path)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True)
        try:
            if p.parent and not p.parent.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(payload + "\n", encoding="utf-8")
        except OSError as exc:
            raise ConfigWriteError(f"cannot export config to {p}: {exc}") from exc

    # -- misc ------------------------------------------------------------------- #
    def reset(self) -> None:
        """Restore every field (including ``extra`` / warnings) to defaults."""
        fresh = Config()
        for f in _dataclass_fields(self):
            setattr(self, f.name, getattr(fresh, f.name))


# --------------------------------------------------------------------------- #
# small tolerant parsers
# --------------------------------------------------------------------------- #
def _check_root_dir(label: str, p: Path, issues: list[str]) -> None:
    """Append human-readable problems for one configured root path (never raises)."""
    try:
        exists = p.exists()
    except OSError as exc:
        issues.append(f"{label}: cannot access path: {p} ({exc})")
        return
    if not exists:
        issues.append(f"{label}: path does not exist: {p}")
        return
    try:
        if not p.is_dir():
            issues.append(f"{label}: path is not a directory: {p}")
            return
    except OSError as exc:
        issues.append(f"{label}: cannot access path: {p} ({exc})")
        return
    try:
        if not os.access(p, os.W_OK):
            issues.append(f"{label}: path is not writable: {p}")
    except OSError:  # pragma: no cover - os.access rarely raises
        pass


def _as_extra_roots(value: Any, warns: list[str]) -> list[dict]:
    """Tolerant parse of ``extra_roots``: invalid entries are dropped with a warning."""
    if not isinstance(value, list):
        warns.append("config: ignoring invalid value for 'extra_roots': expected a list")
        return []
    out: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            warns.append(f"config: dropping invalid extra_roots entry: {item!r}")
            continue
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in EXTRA_ROOT_KINDS:
            warns.append(f"config: dropping extra_roots entry with invalid kind: {kind!r}")
            continue
        path = item.get("path")
        if not isinstance(path, str) or not path.strip():
            warns.append(f"config: dropping extra_roots entry with missing path: {item!r}")
            continue
        entry = dict(item)  # keep unknown keys for forward compatibility
        label = entry.get("label")
        if label is not None and not isinstance(label, str):
            warns.append(f"config: dropping invalid label in extra_roots entry: {label!r}")
            entry.pop("label", None)
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            warns.append(f"config: ignoring invalid 'enabled' in extra_roots entry: {enabled!r}")
            entry.pop("enabled", None)
        out.append(entry)
    return out


def _as_str_list(value: Any, key: str, warns: list[str]) -> list[str]:
    if not isinstance(value, list):
        warns.append(f"config: ignoring invalid value for '{key}': expected a list")
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        else:
            warns.append(f"config: dropping non-string entry in '{key}': {item!r}")
    return out


def _as_optional_str(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"expected string or null, got {type(value).__name__}")


def _as_int_list(value: Any, key: str, warns: list[str]) -> list[int]:
    if not isinstance(value, list):
        warns.append(f"config: ignoring invalid value for '{key}': expected a list")
        return []
    out: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            warns.append(f"config: dropping non-integer entry in '{key}': {item!r}")
            continue
        out.append(item)
    return out


def _as_int(value: Any, key: str, warn) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        warn(key, value)
        return None
    return value
