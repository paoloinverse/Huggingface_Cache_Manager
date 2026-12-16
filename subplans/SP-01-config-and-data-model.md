# SP-01 — Config & Data Model

| Field | Value |
|---|---|
| **Wave** | 1 (Foundation) |
| **Milestones** | M5 (config half) |
| **Depends on** | SP-00 |
| **Blocks** | SP-02 … SP-10 |
| **Status** | ✅ Done (2026-12-16) — see tracking.md LOG |

## Goal
Freeze the shared vocabulary of the whole app: `models.py` dataclasses/enums (the contract every other module consumes) and `config.py` (XDG JSON config with load/save/import/export/reset). Pure stdlib, no Qt.

## Read first
Master plan §4.3 (states), §5.4 (config fields), §3 (layout). `subplans/00-index.md` → "Shared contracts".

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/models.py` | enums + dataclasses listed in 00-index, with `label`/`hop_count` properties and `to_dict()` helpers for JSON dumping |
| `src/hf_analyst/config.py` | `Config` dataclass, `config_dir()`, `config_path()`, `Config.load()`, `.save()`, `.to_dict()`, `.from_dict()`, `import_json(path)`, `export_json(path)`, `.reset()`, `.tier_for(path) -> StorageTier`, `.validate() -> list[str]` |
| `tests/test_models.py`, `tests/test_config.py` | unit tests |

## Requirements

### models.py
1. All enums subclass `(str, Enum)` so they serialize to JSON cleanly.
2. `SymlinkChain.label` returns exactly: `"Real file"`, `"1-hop"`, `"Cascaded (2-hop)"`, `"Cascaded (N-hop)"` for N≥3, `"Broken"`, `"Loop"`, `"Denied"`.
3. `ModelEntry.repo_id` is `"org/name"`; `org`/`name` split from the directory name `models--<org>--<name>` (`--` inside the name is allowed: split on the **first** `--` only). Add `ModelEntry.from_dirname(dirname) -> tuple[org, name]` and `ModelEntry.dirname -> "models--org--name"`.
4. Sizes: `size_logical` (bytes reachable through snapshot entries, each distinct real blob counted once), `size_shared` (part of `size_logical` whose blob is referenced by another model), `size_exclusive = size_logical - size_shared`.
5. Dataclasses are mutable (scanner fills them progressively) except `MountInfo`, `SymlinkHop`, `BlobRef`, `FileEntry` which are `frozen=True`.
6. `CacheScan.to_json()` / `from_json()` round-trips (Paths as str, datetimes ISO 8601) — used by the CLI dump in SP-05/SP-10.
7. No imports outside stdlib.

### config.py
8. Config file: `$XDG_CONFIG_HOME/hf-cache-analyst/config.json` (default `~/.config/hf-cache-analyst/config.json`). `config_dir()` honours `XDG_CONFIG_HOME`.
9. Fields (JSON keys exactly): `version` (int, =1), `cache_root_override` (str|null), `hot_storage_path` (str|null), `cold_storage_path` (str|null), `last_custom_move_dir` (str|null), `default_move_style` (`"symlink"`|`"prune"`), `window_geometry` (base64 str|null), `window_state` (base64 str|null), `column_widths` (list[int]), `window_splitter_sizes` (list[int]).
10. `from_dict` tolerates unknown keys (keep them in `.extra`), missing keys (use defaults), wrong types (fall back to default and record a warning string). `load()` on a corrupt/non-JSON file: rename it to `config.json.bak-<timestamp>`, return defaults, put the reason in `config.load_warnings`.
11. `save()` is atomic: write `config.json.tmp` in the same dir, `os.replace`. Creates the directory with `0o700`. Never raises on read-only FS? — it should raise `ConfigWriteError` (subclass of `OSError`) so the UI can show it.
12. Paths: expand `~`, do **not** resolve symlinks, keep as given (relative paths → make absolute against CWD). `validate()` returns human-readable problems: hot == cold, hot inside cold (or vice versa), path not existing, path not a directory, path not writable, cache_root_override missing.
13. `tier_for(path)`: longest-prefix match against `hot_storage_path` → `HOT`, `cold_storage_path` → `COLD`, else `OTHER`. Symlink-resolve `path` first; if `path` is itself a symlink, also test the link's own location — if the link is inside cache root and the target is inside hot/cold, return that tier (this is the Move & Symlink case).
14. `import_json(path)` validates and replaces in-memory config, returns the list of warnings; `export_json(path)` writes pretty-printed JSON with `indent=2, sort_keys=True`; both must not touch the live file until `.save()`.
15. No Qt import: geometry is opaque base64 text here; SP-06 converts to/from `QByteArray`.

## Acceptance criteria
- [ ] `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_models.py tests/test_config.py -q` passes
- [ ] `python -c "from hf_analyst import models, config"` works with no Qt installed
- [ ] Round-trip: `Config.from_dict(Config().to_dict()) == Config()`
- [ ] Corrupt-file test leaves `config.json.bak-*` and defaults

## Test plan
`test_models.py`: enum json values; `from_dirname("models--unsloth--Qwen4-35B-A3B-GGUF")`; label strings for 0/1/2/3-hop, broken, loop; `to_json/from_json` round-trip with a populated `CacheScan`.
`test_config.py`: XDG override via `monkeypatch.setenv`; defaults when missing; unknown key preserved; wrong type tolerated; corrupt file backup; atomic save (tmp file gone); `validate()` cases; `tier_for` with symlinked model dir; import/export.

## Out of scope
Reading the filesystem for scanning (SP-02+). Any UI.

## Risks & notes
- The data model is the contract: if a later subplan needs a new field, add it with a default value and append an ADL entry — do not rename existing fields.
- `size_exclusive` matters for the delete/move engines (shared-blob safety).

## Handoff
Append ADL entries for any field added; note the exact JSON schema in `tracking.md`.
