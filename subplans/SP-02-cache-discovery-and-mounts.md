# SP-02 — Cache Discovery & Mount Detection

| Field | Value |
|---|---|
| **Wave** | 1 (Foundation) |
| **Milestones** | M1 |
| **Depends on** | SP-01 |
| **Blocks** | SP-03 … SP-10 |
| **Status** | ✅ Done (2026-12-16) — see tracking.md LOG |

## Goal
Answer two questions deterministically, with zero third-party deps: **where is the cache?** and **what filesystem/mount is any path on (and is it read-only)?** Deliver `MountTable` + `discover_cache_root()` + the first half of `scanner.py`.

## Read first
Master plan §4.1 (discovery priority, non-standard arrangements), §2 (mount detection row).

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/scanner.py` | section "Mounts & discovery": `MountInfo`, `MountTable`, `read_mounts()`, `find_mount()`, `discover_cache_root()`, `is_cross_device()`, `probe_cache_root()` |
| `tests/test_mounts.py`, `tests/test_discovery.py` | unit tests (synthetic `/proc/mounts` text, no real mounts needed) |

## Requirements

### Mount table
1. `read_mounts(path="/proc/mounts") -> MountTable`. Parse each line: `device mountpoint fstype options [dump pass]`. Decode octal escapes (`\040` space, `\011` tab, `\012` newline, `\134` backslash). Skip blank/malformed lines and collect them in `MountTable.warnings`. Missing/unreadable file → empty table + warning (never raise).
2. `MountTable` holds entries in file order (later lines override earlier for the same mountpoint) and provides:
   - `for_path(path) -> MountInfo | None` — longest mountpoint prefix match on the **resolved real path** (`Path.resolve(strict=False)`), component-wise (so `/home/a` does not match `/home/ab`). `None` if nothing matches.
   - `is_read_only(path) -> bool` — `True` if the matched mount has `ro` in options, or if the mount is unknown **and** `os.access(path, os.W_OK)` is false for an existing path.
   - `is_mountpoint(path) -> bool` — `os.path.ismount(path)` OR the path equals a mountpoint in the table.
   - `mountpoints() -> list[Path]`, `__len__`.
3. `MountInfo` fields: `device`, `mountpoint`, `fstype`, `options: tuple[str,...]`, `read_only: bool` (derived: `"ro" in options`), `is_bind: bool` (True when the same `device` string appears for more than one mountpoint in the table, or fstype is `none`/`bind`), `label` for display (`"ext4 on /dev/nvme1n1p1"`).
4. `is_cross_device(a, b) -> bool`: compare `os.stat(a).st_dev != os.stat(b).st_dev`, falling back to comparing matched `MountInfo.device`; missing paths → `False` + no raise.

### Discovery
5. `discover_cache_root(config=None, env=None) -> tuple[Path, str]` — first hit wins, `rule` is a short machine-readable string:
   1. `config.cache_root_override` → rule `"config_override"`
   2. `HF_HUB_CACHE` → `"env:HF_HUB_CACHE"`
   3. `HF_HOME` → `Path(HF_HOME)/"hub"` → `"env:HF_HOME"`
   4. `HUGGINGFACE_HUB_CACHE` → `"env:HUGGINGFACE_HUB_CACHE"`
   5. `XDG_CACHE_HOME` → `Path(XDG_CACHE_HOME)/"huggingface"/"hub"` → `"env:XDG_CACHE_HOME"`
   6. default `~/.cache/huggingface/hub` → `"default"`
   Empty-string env vars count as unset. `env` defaults to `os.environ`. Expand `~`; make absolute. Do **not** require existence here.
6. `probe_cache_root(path, mounts) -> CacheRootInfo` describing a non-standard arrangement (dataclass in `scanner.py`):
   `path`, `exists`, `real_path`, `is_symlink` (root itself is a symlink), `is_mountpoint`, `mount: MountInfo|None`, `read_only: bool`, `model_count`, `symlinked_models: list[tuple[str, Path]]` (dirs `models--*` that are symlinks → their target), `readonly_models: list[str]`, `problems: list[str]`.
   - A `models--*` directory that is a symlink whose target escapes `real_path` ⇒ recorded in `symlinked_models` (this is the Move & Symlink tiering state).
   - Detect bind-mounted model dirs (`os.path.ismount(model_dir)` true while parent is not a mountpoint).
   - Root missing → `exists=False`, `problems=["cache root does not exist: …"]`, never raise.
7. Everything must be permission-safe: wrap `os.stat`, `os.scandir`, `os.readlink` in try/except `OSError` and record to `problems`.
8. Performance: `probe_cache_root` does one `scandir` of the cache root only (no recursive walk). Target: <50 ms on the 121 GB live cache.

## Acceptance criteria
- [ ] `pytest tests/test_mounts.py tests/test_discovery.py -q` passes
- [ ] `read_mounts()` on the live `/proc/mounts` returns >10 entries, no warnings
- [ ] On the live cache: `discover_cache_root()` (no env overrides) → `~/.cache/huggingface/hub` rule `default`; with `HF_HUB_CACHE` set → that path, rule `env:HF_HUB_CACHE`
- [ ] `probe_cache_root(live)` on the real cache reports 4 models, 0 symlinked models, 0 problems, mount fstype `ext4`
- [ ] No `psutil` / third-party import in `scanner.py`

## Test plan
`test_mounts.py`: parse fixture text with `\040` escapes, malformed lines, `ro` option, longest-prefix (`/home/a` vs `/home/ab`), bind detection, `is_read_only` fallback, unreadable file.
`test_discovery.py`: precedence order (each rule, with earlier ones unset), empty-string env treated as unset, `HF_HOME/hub` join, `XDG_CACHE_HOME` join, `config_override` wins over env, missing root → problems, symlinked model dir detected (`external_model_cache` fixture), read-only mount → `read_only=True`, `realcache` marker test against the live cache (skipped if absent).

## Out of scope
Symlink chain tracing (SP-03), state/quant (SP-04), UI.

## Risks & notes
- In this sandbox `/proc/mounts` is a container view with many `ro` bind mounts of `/usr/*` — do not assume `/home` is `rw` just because the table says so; keep the `os.access` fallback.
- Never call `Path.resolve()` on something that may not exist without `strict=False`.
- Symlink loops: `resolve(strict=False)` on a loop raises `RuntimeError` in some versions — catch `(OSError, RuntimeError)`.

## Handoff
`scanner.py` exists with a `# --- SP-03 ---` marker section for the next subplan. Log mount-table output on this machine in `tracking.md`.
