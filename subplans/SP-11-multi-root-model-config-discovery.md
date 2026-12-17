# SP-11 — Multi-Root Data Model, Config Schema & Cache-Tree Discovery

| Field | Value |
|---|---|
| **Wave** | 5 (Multi-tree foundation) |
| **Milestones** | M10 |
| **Depends on** | SP-04 (scan contracts), SP-10 (v0.1 baseline) |
| **Blocks** | SP-12, SP-13, SP-14, SP-15 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
Give the app a first-class vocabulary for **several independent cache trees** and discover the ones that exist on the machine deterministically and safely (headless, stdlib only): the primary Hugging Face cache, Unsloth Studio / Unsloth Desktop model storage, LM Studio model storage, user-added external HF-style caches and arbitrary model-storage folders. No folder scanning yet (SP-12), no UI (SP-13/14).

## Read first
Master plan §4.1 (discovery priority), §5.4 (config). `00-index.md` contracts + "Empirical facts" below. Existing `scanner.discover_cache_root()`, `models.py`, `config.py`.

## Empirical facts (measured from upstream sources, 2026-12-17)
- **Unsloth Studio / Unsloth Desktop** (same `~/.unsloth/studio` tree):
  - Local models folder: `~/.unsloth/studio/models` (docs: "Local models stored in `~/.unsloth/studio/models`").
  - Studio root override: `UNSLOTH_STUDIO_HOME` (or legacy `STUDIO_HOME`) → `<override>/models`; master root `UNSLOTH_HOME` → `<master>/studio/models`; portable/studio HF cache: `<studio_root>/cache/huggingface/hub` (`storage_roots.cache_root() = studio_root()/"cache"`, `hf_cache_settings`).
  - Custom HF cache home is persisted in `<studio_root>/studio.db` (`app_settings` table, key `hugging_face_cache_home`, plus history/download-home lists); custom model folders may also be recorded there. Best-effort **read-only** sqlite probe is allowed; failure is ignored.
- **LM Studio**:
  - Default models folder: `~/.lmstudio/models`; layout `<publisher>/<model>/<file>.gguf` (+ optional `model.yaml`, MLX `*.safetensors` + `config.json`).
  - Custom folder: `~/.lmstudio/settings.json` key `downloadsFolder` (may carry a UTF-8 BOM → read with `utf-8-sig`; confirmed in Unsloth's own `storage_roots._lmstudio_downloads_folder`).
  - Legacy: `~/.cache/lm-studio/models`; Flatpak: `~/.var/app/ai.lmstudio.lm-studio/.lmstudio/models`.
  - `~/.lmstudio/hub/models` holds *virtual model metadata*, not weights — do not auto-scan it.
- **External HF-style cache**: a path containing `models--*` dirs and/or `blobs/` (classic/shared-blob layout); a parent dir containing `hub/models--*` is normalised to its `hub` child.
- **Arbitrary models folder**: `<publisher>/<model>/files…` or `<model>/files…` (GGUF/safetensors/MLX/ONNX…).

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/models.py` | `RootKind`, `LayoutKind`, `ModelRoot`; new appended fields on `ModelEntry` (`root_id`, `root_kind`, `layout`) and `BlobRef` (`root_id`); `CacheScan.roots`; JSON round-trip |
| `src/hf_analyst/roots.py` (new) | `discover_roots()`, `detect_layout()`, `root_id_for()`, `make_root()`, `normalize_root_path()`, `validate_root()`, `root_for_model()`, `models_in_root()`, per-kind detectors + `studio.db` / LM Studio settings probes |
| `src/hf_analyst/config.py` | `unsloth_models_path`, `lmstudio_models_path`, `extra_roots`, `auto_roots`, `disabled_root_ids`; tolerant parse/validate/import/export |
| `tests/test_roots.py` (new), additions to `tests/test_config.py`, `tests/test_models.py` | discovery matrix, config schema, JSON round-trips |

## Requirements

### Data model (`models.py`)
1. `class RootKind(str, Enum)`: `HF_CACHE = "hf_cache"` (primary), `HF_CACHE_EXTERNAL = "hf_cache_external"`, `UNSLOTH = "unsloth"` (Studio + Desktop), `LMSTUDIO = "lmstudio"`, `MODELS_FOLDER = "models_folder"`. `class LayoutKind(str, Enum)`: `HF_HUB = "hf_hub"`, `PUBLISHER_MODEL = "publisher_model"`, `FLAT = "flat"`, `UNKNOWN = "unknown"`.
2. `ModelRoot` dataclass (mutable, JSON round-trip via `to_dict`/`from_dict`):
   `id: str`, `kind: RootKind`, `path: Path | None`, `label: str = ""`, `source: str = ""` (detection rule, e.g. `"env:HF_HUB_CACHE"`, `"lmstudio:downloadsFolder"`, `"user"`, `"override:unsloth_models_path"`), `enabled: bool = True`, `user_defined: bool = False`, `exists: bool = False`, `real_path: Path | None = None`, `layout: LayoutKind = LayoutKind.UNKNOWN`, `read_only: bool = False`, `mount: MountInfo | None = None`, `model_count: int = 0`, `total_unique_bytes: int = 0`, `total_logical_bytes: int = 0`, `warnings: list[str] = []`, `problems: list[str] = []`.
   - Properties: `display_name` (`label` or a per-kind default: "Hugging Face cache", "External HF cache", "Unsloth Studio models", "LM Studio models", "Models folder"), `is_hf_layout` (`layout is LayoutKind.HF_HUB`).
   - Append-only evolution: new fields always get defaults; `from_dict` ignores unknown keys.
3. `ModelEntry` gains three **appended** fields (after `stale_locks`, all with defaults so positional construction and old JSON keep working): `root_id: str = ""`, `root_kind: RootKind = RootKind.HF_CACHE`, `layout: LayoutKind = LayoutKind.HF_HUB`. `BlobRef` gains `root_id: str = ""` appended. `to_dict`/`from_dict` serialise the enums as their string values and tolerate missing keys (old scans → HF defaults).
4. `CacheScan` gains `roots: list[ModelRoot] = field(default_factory=list)` appended. `cache_root` stays the **primary HF root** for backwards compatibility (CLI, legacy tests, operations default). `to_dict`/`from_dict`/`to_json` include `roots` and tolerate its absence (missing → `[]`).
5. Helper functions (in `roots.py`, re-exported where handy):
   - `root_for_model(scan, model) -> ModelRoot | None` — by `model.root_id`, fallback: the root whose real path contains `model.real_path`; `None` for legacy scans without roots.
   - `models_in_root(scan, root_id) -> list[ModelEntry]`; `group_models_by_root(scan) -> dict[str, list[ModelEntry]]` (ordered by `scan.roots` order, unknown root id last under `""`).

### Config (`config.py`)
6. New persisted fields (JSON keys = field names, `CONFIG_VERSION` stays 1):
   - `unsloth_models_path: str | None = None` — explicit override for the Unsloth models folder.
   - `lmstudio_models_path: str | None = None` — explicit override for the LM Studio models folder.
   - `extra_roots: list[dict] = []` — user-added trees: `{"kind": "hf_cache_external"|"unsloth"|"lmstudio"|"models_folder", "path": "<abs>", "label": "<optional>", "enabled": true}`.
   - `auto_roots: bool = True` — auto-detect Unsloth/LM Studio/extra known locations (primary HF root is always discovered).
   - `disabled_root_ids: list[str] = []` — auto-detected roots the user hid (kept discoverable, skipped by scans, `enabled=False`).
7. Tolerant parsing: unknown/invalid entries in `extra_roots` are dropped with a `load_warnings` message (bad kind, missing/empty path, non-dict); wrong types for the new scalars fall back to defaults + warning; old config files load unchanged. `to_dict`/`from_dict`/`import_json`/`export_json` round-trip the new fields; `validate()` reports (amber, non-fatal): override/extra paths that do not exist / are not dirs / are not writable, duplicate or nested root paths, invalid `extra_roots` kinds, `disabled_root_ids` non-strings. Never raise.

### Discovery (`roots.py`)
8. `root_id_for(kind, path) -> str` — deterministic, path-based: `f"{kind.value}:{sha1(normcase(str(abs_path))).hexdigest()[:10]}"` (no `resolve()` on missing paths; `strict=False`, catch `(OSError, RuntimeError)`). Same kind+path ⇒ same id across runs/rescans (check-state preservation); different path ⇒ different id.
9. `detect_layout(path, *, max_entries=256) -> LayoutKind` — one permission-safe `scandir`: `HF_HUB` if any `models--*` dir or a `blobs/` dir exists; else `MODELS_FOLDER`-ish (`UNKNOWN` at root level; the root's layout is `HF_HUB` or `UNKNOWN`/folder — SP-12 resolves folder sub-layout per model); missing/unreadable → `UNKNOWN`. Never raises; stop early after the first match.
10. `normalize_root_path(value) -> Path` — expand `~`, make absolute, never resolve symlinks; if `value/hub` is a directory containing `models--*` or `blobs/`, return `value/hub` (so users can add either `~/.cache/huggingface` or `.../hub`); otherwise `value`.
11. `discover_roots(config=None, env=None, *, home=None, mounts=None) -> list[ModelRoot]` — deterministic order: **primary HF**, **Unsloth** (models + studio HF cache), **LM Studio**, then **user `extra_roots`** in config order. `env` defaults to `os.environ`; `home` defaults to `Path.home()` (test seam; guard `Path.home()` errors). For each candidate:
    - **Primary HF** (`kind=HF_CACHE`, label "Hugging Face cache"): `discover_cache_root(config, env)` (existing priority: config override → `HF_HUB_CACHE` → `HF_HOME/hub` → `HUGGINGFACE_HUB_CACHE` → `XDG_CACHE_HOME/huggingface/hub` → default). Always present even when missing (empty-state contract); `source` = existing rule; `layout=HF_HUB`; `exists`, `real_path`, `read_only`/`mount` from `probe_cache_root`/`MountTable` when `mounts` given (or lazily via `probe_cache_root`); id = `root_id_for(...)`.
    - **Unsloth Studio / Desktop** (`kind=UNSLOTH`, label "Unsloth Studio models"):
      - override `config.unsloth_models_path` → source `"override:unsloth_models_path"`, `user_defined=True` (included even if missing, `problems=["path does not exist"]`).
      - else env: `UNSLOTH_STUDIO_HOME` → `<v>/models` (`"env:UNSLOTH_STUDIO_HOME"`), `STUDIO_HOME` → `<v>/models` (`"env:STUDIO_HOME"`), `UNSLOTH_HOME` → `<v>/studio/models` (`"env:UNSLOTH_HOME"`).
      - defaults (only if the directory exists): `~/.unsloth/studio/models` (`"default"`), `<studio_root>/cache/huggingface/hub` (`"studio:cache"`, `layout=HF_HUB`, label "Unsloth Studio HF cache").
      - best-effort read-only `studio.db` probe: if `<studio_root>/studio.db` exists, open with `sqlite3` URI `mode=ro` (timeout ≤ 1 s, `immutable=1` fallback) and read `app_settings`; `hugging_face_cache_home` → `<value>/hub` as an `UNSLOTH` `HF_HUB` root (source `"studio:db"`), and any other string value under a key whose name contains `"model"` that is an absolute existing directory → `UNSLOTH` root. Any sqlite/OS/parse error → silently skipped (debug log only).
    - **LM Studio** (`kind=LMSTUDIO`, label "LM Studio models"):
      - override `config.lmstudio_models_path` (source `"override:lmstudio_models_path"`, `user_defined=True`, included even if missing).
      - else `~/.lmstudio/settings.json` → `downloadsFolder` (string only, read `utf-8-sig`, corrupt file tolerated → source `"lmstudio:settings"`).
      - `~/.lmstudio/models` (`"default"`), `~/.cache/lm-studio/models` (`"legacy"`), `~/.var/app/ai.lmstudio.lm-studio/.lmstudio/models` (`"flatpak"`). Only existing dirs; dedupe by realpath. **Never** auto-add `~/.lmstudio/hub/models` (metadata only).
    - **Extra roots** from `config.extra_roots` (in order): kind from entry; path normalised (`normalize_root_path`); `user_defined=True`, `source="user"`, `label` from entry or default; `enabled` from entry; `layout = detect_layout(path)` (`HF_HUB` if detected; for `hf_cache_external` force `HF_HUB`; for `models_folder` keep `HF_HUB` if it really is one, else `UNKNOWN`/folder). Include even if missing (problem recorded) so the user sees the broken entry.
12. `make_root(kind, path, *, label="", source="user", enabled=True, user_defined=False, env=None, home=None, mounts=None) -> ModelRoot` — fills id, exists, real_path, layout, mount/read_only via `MountTable` when provided, problems; used by discovery, UI (SP-14) and tests.
13. **Dedupe & precedence**: canonical key = `normcase(str(realpath_lenient(path)))`. Priority: explicit override/user > env > app settings > default. First root wins; later duplicates are dropped and the kept root records a warning `"also detected as <kind> (<source>)"`. Nested roots (one real path inside another) are kept but both get a warning (`"nested inside <other>"`) — SP-12 dedupes models and totals. `config.disabled_root_ids` marks matching roots `enabled=False` (kept in list); `config.auto_roots is False` drops auto-detected non-primary roots (primary HF + user extras + overrides stay).
14. `validate_root(root) -> list[str]` / `validate_roots(roots) -> list[str]` — human-readable problems (missing path, not a directory, unreadable, duplicate id/path, nested roots) used by config validation and `RootsDialog` (SP-14).
15. Everything permission-safe and never-raising: wrap `stat`, `scandir`, `readlink`, JSON and sqlite access in try/except `(OSError, ValueError, sqlite3.Error, RuntimeError)`; record into `root.problems` / `root.warnings`. No Qt, no `huggingface_hub`; stdlib only (`sqlite3` is stdlib).

## Acceptance criteria
- [ ] `pytest tests/test_roots.py tests/test_config.py tests/test_models.py -q` passes
- [ ] Synthetic `home`: `~/.unsloth/studio/models`, `~/.lmstudio/models`, `~/.lmstudio/settings.json` (`downloadsFolder` → custom dir), legacy `~/.cache/lm-studio/models` all detected with correct kind/label/source/layout and no duplicates
- [ ] Env overrides: `UNSLOTH_STUDIO_HOME`, `STUDIO_HOME`, `UNSLOTH_HOME`; config overrides `unsloth_models_path`/`lmstudio_models_path` win over env/defaults; missing override root appears with `exists=False` + problem
- [ ] `extra_roots` of kinds `hf_cache_external` (path given as `.../huggingface` → normalised to `.../hub`) and `models_folder` are discovered in config order; `auto_roots=False` hides auto Unsloth/LM Studio roots; `disabled_root_ids` yields `enabled=False`
- [ ] Duplicate realpath detected once (first wins, warning on kept root); nested roots flagged; `validate_roots()` reports missing/duplicate/nested
- [ ] Old config JSON loads with defaults; `Config.from_dict(cfg.to_dict()) == cfg`; export/import round-trips `extra_roots`/overrides; corrupt `extra_roots` entries → warnings, never exceptions
- [ ] `CacheScan.from_json(scan.to_json())` round-trips `roots`, `ModelEntry.root_id/root_kind/layout`, `BlobRef.root_id`; old JSON without those keys loads with HF defaults
- [ ] Live home: `discover_roots(Config())` returns the real HF root (`~/.cache/huggingface/hub` rule `default`), no exceptions, discovery < 50 ms
- [ ] `roots.py` / `models.py` / `config.py` import no Qt and no third-party package (scaffold guard test extended)

## Test plan
`test_roots.py`: `root_id_for` stability/case; `detect_layout` on HF hub, models folder, empty, missing, unreadable; `normalize_root_path` hub-subdir cases; `discover_roots` with `home=tmp` + synthetic dirs (each rule, precedence, missing override, LM Studio BOM settings, legacy + flatpak paths, studio env + `UNSLOTH_HOME`, synthetic `studio.db` sqlite fixture with `hugging_face_cache_home` and a model key, corrupt settings/db tolerated); extra roots (valid/invalid/normalised/duplicate/nested); `disabled_root_ids`/`auto_roots`; `validate_roots`; `make_root` mount/read-only via fake `MountTable`.
`test_config.py`: new fields defaults, round-trip, invalid entries warnings, validate() messages, import/export.
`test_models.py`: new enum/field JSON round-trips, `from_dict` backward compatibility, `root_for_model`/`group_models_by_root`.

## Out of scope
Scanning folder layouts (SP-12), tree model/delegates (SP-13), main-window UI/dialogs/operations routing (SP-14), CLI/README/e2e (SP-15).

## Risks & notes
- Paths differ per OS (macOS `~/Library/Application Support/...`, Windows `%USERPROFILE%`); always derive from `home`/`env` seams, never hardcode Linux-only separators.
- LM Studio may rewrite `settings.json` with a BOM or corrupt it mid-write — tolerate everything; never write to other apps' files.
- `studio.db` may be locked by a running Unsloth Studio; open read-only with a short timeout and swallow failures (detection is a bonus, not a requirement).
- `Path.home()` can raise when `$HOME` is unset; guard and fall back to `Path(".")` with a warning.
- Do not call `resolve()` on paths on dead mounts (`can hang`); use `strict=False` and only resolve after existence checks where needed.

## Handoff
Log the final candidate lists, precedence table and `studio.db` findings in `tracking.md` (ADL-45/46). SP-12 consumes `discover_roots()` + `ModelRoot.layout`; SP-14 consumes `RootsDialog` validation helpers.
