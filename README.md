# HF Cache Analyst

A native Linux desktop app (PySide6 / Qt 6) that shows you what is really inside
your Hugging Face Hub cache (`~/.cache/huggingface/hub`), explains its symlinks,
and lets you move models between drives and delete them safely.  It manages
**several cache trees at once** — the main Hugging Face cache, Unsloth Studio /
Desktop models, LM Studio models, external Hugging Face caches and arbitrary
models folders — in one window.

## What it does

- **Shows what is really on disk.** Every model in every cache tree with its
  state (complete / partial / aborted), its real size, its quantizations
  (`Q4_K_M`, `Q8_0`, …) and where its files actually live — following Hugging
  Face's symlinks, including the two-hop "cascaded" links of the
  `huggingface_hub` 1.x shared-blob layout, all the way to the real file on the
  real drive.
- **Manages multiple cache trees.** The primary Hugging Face cache is found
  automatically, Unsloth Studio and LM Studio model folders are detected when
  they exist, and you can add external Hugging Face caches or plain models
  folders with `+ Add tree`. Each tree gets its own collapsible root row,
  filter chip and read-only status.
- **Moves models between drives without breaking Hugging Face.** Move a model to
  a slow "cold" disk and the cache entry becomes a single symlink, so
  `transformers`, `diffusers`, `vllm`, `llama.cpp` and friends keep working with
  no environment-variable hacks. Or "prune" the model out of the cache entirely.
- **Deletes and recovers safely.** Deleting frees the bytes a model really owns
  (blobs shared with other models are kept by reference count) behind a double
  confirmation, and incomplete downloads can be resumed with `huggingface_hub`.

## Screenshot

> _Screenshot placeholder: add `docs/screenshot.png` and reference it here._

## Install (Ubuntu 24.04 / 26.04 LTS)

1. Install the system prerequisites (once):

   ```bash
   sudo apt update && sudo apt install -y python3 python3-venv python3-pip libxcb-cursor0 libegl1 libxkbcommon0
   ```

2. Clone the repository and run the installer:

   ```bash
   git clone https://github.com/paoloinverse/Huggingface_Cache_Manager.git hf-cache-analyst
   cd hf-cache-analyst
   chmod +x install.sh
   ./install.sh
   ```

3. Launch **HF Cache Analyst** from the Ubuntu app grid (press Super and type
   "HF Cache Analyst"), or from a terminal:

   ```bash
   ./.venv/bin/hf-cache-analyst
   ```

What `install.sh` does: creates a private virtual environment in `.venv/`,
installs the dependencies from `requirements.txt` (`PySide6-Essentials`,
`huggingface_hub`), installs this project into it, and writes the launcher
`~/.local/share/applications/hf-cache-analyst.desktop` so the app appears in the
app grid. It never uses `sudo`, and it is safe to run again at any time.
`./install.sh --dry-run` prints every step without doing it.

## First run

The app finds your cache trees automatically:

- the **Hugging Face cache** — first the path saved in Settings
  (`cache_root_override`), then `HF_HUB_CACHE`, `HF_HOME/hub`,
  `HUGGINGFACE_HUB_CACHE`, `XDG_CACHE_HOME/huggingface/hub`, and finally
  `~/.cache/huggingface/hub`;
- an **Unsloth Studio** models folder (`~/.unsloth/studio/models`, or the path
  from `UNSLOTH_STUDIO_HOME` / `STUDIO_HOME` / `UNSLOTH_HOME`), when it exists;
- an **LM Studio** models folder (`~/.lmstudio/models`, the
  `downloadsFolder` from `~/.lmstudio/settings.json`, or the legacy / Flatpak
  locations), when it exists;
- any **external Hugging Face cache** or **models folder** you added earlier
  (saved in the config as `extra_roots`).

The status bar shows `N tree(s) · <primary path>`; hover it for per-tree details
(path, discovery rule, model count, read-only, warnings). A tree bar above the
table shows one chip per tree (`All trees`, then `<label> (<N>)`, with a
coloured kind dot and a ` · RO` suffix on read-only mounts).

The tree has four levels:

- **Tree root** (e.g. `Hugging Face cache`, `Unsloth Studio models`,
  `LM Studio models`) — ticking it selects every model of that tree. Its row
  shows the tree's worst state, unique size, quantizations, kind and path.
- **Organization / Publisher** (e.g. `unsloth`, `lmstudio-community`; flat
  folder models sit under `(models)`) — ticking it selects all of its models.
- **Model** (e.g. `Qwen4-35B-A3B-GGUF`) — with columns for state, size
  (logical / shared / exclusive), quantizations, storage & symlinks, and target
  path.
- **Details** — expand a model to see every snapshot file with its symlink
  chain (`snapshot → blob → shared blob`), its problems and its shared blobs;
  folder models list their real files and quants instead.

Colours and badges:

| Colour | Meaning |
|---|---|
| 🟢 Green | complete and healthy |
| 🟡 Amber | partial — `.incomplete` files or an active download lock |
| 🔴 Red | aborted — broken symlinks, missing snapshots, corrupted files |
| 🔵 Blue chain | a standard one-hop Hugging Face symlink |
| 🟠 Orange chain | a cascaded (two-or-more-hop) symlink through the shared blob store |
| 💾 Cyan | the model lives outside its tree root (symlinked model dir / bind mount) |
| 🔥 Hot / ❄️ Cold | the model sits inside the Hot or Cold path configured in Settings |
| `RO` | the tree is on a read-only mount (move / delete / redownload disabled) |

## Supported cache trees

| Kind | Auto-detected locations | Override config key | Layout | Operations |
|---|---|---|---|---|
| `hf_cache` — primary Hugging Face cache | `cache_root_override` → `HF_HUB_CACHE` → `HF_HOME/hub` → `HUGGINGFACE_HUB_CACHE` → `XDG_CACHE_HOME/huggingface/hub` → `~/.cache/huggingface/hub` | `cache_root_override` | HF hub (`models--*` + `blobs/`, classic or shared-blob) | Move, Delete, Redownload |
| `unsloth` — Unsloth Studio / Desktop | `UNSLOTH_STUDIO_HOME` / `STUDIO_HOME` → `<dir>/models`; `UNSLOTH_HOME` → `<dir>/studio/models`; default `~/.unsloth/studio/models`; studio HF cache `<studio>/cache/huggingface/hub`; best-effort read-only `studio.db` probe | `unsloth_models_path` | models folder (flat `<model>` or `<org>/<name>`) or HF hub for the studio cache | Move, Delete (Redownload only on the HF-hub studio cache) |
| `lmstudio` — LM Studio | `~/.lmstudio/settings.json` → `downloadsFolder`; `~/.lmstudio/models`; legacy `~/.cache/lm-studio/models`; Flatpak `~/.var/app/ai.lmstudio.lm-studio/.lmstudio/models` | `lmstudio_models_path` | `<publisher>/<model>/<files>` (gguf / safetensors / MLX, `model.yaml`) | Move, Delete |
| `hf_cache_external` — another Hugging Face cache | added by you (`+ Add tree` or `extra_roots`); `.../huggingface` is normalised to `.../huggingface/hub` | `extra_roots` entry | HF hub | Move, Delete, Redownload |
| `models_folder` — any models folder | added by you (`+ Add tree` or `extra_roots`) | `extra_roots` entry | `<publisher>/<model>/…` or `<model>/…` | Move, Delete |

Notes:

- `~/.lmstudio/hub/models` is **not** scanned: it holds LM Studio virtual
  metadata, not weights.
- Folder trees are walked shallowly (hidden directories skipped, bounded depth)
  and only tiny `config.json` / `model.yaml` files are read — never model
  weights.
- A tree on a **read-only mount** is listed and inspectable, but Move, Delete
  and Redownload are disabled for its models (the status bar explains why).

## Adding a tree

Three ways to add or change a tree — none of them needs a restart:

1. **`+ Add tree`** (tree bar) opens a folder picker for:
   `Hugging Face cache…`, `Models folder…`, `Unsloth Studio models…` or
   `LM Studio models…`. The choice is saved to `extra_roots` and the scan
   restarts.
2. **`Manage trees…`** (tree bar) — or `File → Settings… → Cache Trees…` —
   opens the **Cache Trees** dialog: one row per tree with an `On` checkbox,
   kind, editable label and path, source (`default`, `env:…`, `user`, …),
   status (`found` / `missing` / `not a dir` / `read-only` / `N models`) and a
   `Remove` / `Reset` button. `Add tree:` + `Add…` adds a row, `Auto-detect
   trees` toggles auto-detection, and the amber label shows validation problems
   (missing path, not a directory, nested/duplicate trees) before you press OK.
3. **Right-click a tree root row** in the table: `Rescan`, `Copy path`,
   `Edit path…`, and `Remove tree` (user-added / override trees) or
   `Hide tree` / `Show tree` (auto-detected trees).

Config keys (in `~/.config/hf-cache-analyst/config.json`):

| Key | Meaning |
|---|---|
| `cache_root_override` | primary Hugging Face cache path (overrides env discovery) |
| `unsloth_models_path` | Unsloth models folder override |
| `lmstudio_models_path` | LM Studio models folder override |
| `extra_roots` | list of user trees: `{"kind": "hf_cache_external" \| "unsloth" \| "lmstudio" \| "models_folder", "path": "...", "label": "", "enabled": true}` |
| `auto_roots` | `true` (default) auto-detects Unsloth / LM Studio trees; `false` keeps only the primary HF cache, overrides and `extra_roots` |
| `disabled_root_ids` | ids of auto-detected trees hidden with `Hide tree` |

`File → Export Configuration…` / `Import Configuration…` include all of these,
so your trees move with the rest of the settings.

## Moving models

Select one or more models (on any number of trees), then pick **Move to Hot**,
**Move to Cold** or **Move Elsewhere…**. The destination is the Hot / Cold path
from `File → Settings…` (or any folder you choose). Before anything is copied
the app checks that the destination is writable and has at least 5 % more free
space than the model needs.

Two move styles (toggle in the toolbar, default in Settings):

| | Move & Symlink (keep usable) | Prune & Move (detach) |
|---|---|---|
| Still works with `transformers` / `vllm` / `llama.cpp`? | **Yes** — the cache entry becomes a symlink to the new location | **No** — the model is no longer in the Hugging Face cache |
| Frees the cache entry? | No — `models--…` (or the folder model) stays, as one symlink | **Yes** — the source entry is removed from the tree |
| What is written | a flattened, self-contained copy of the model with clean one-hop links (HF) or real files only (folder trees) | the same flattened copy |
| Shared blobs | the shared blob store is not touched | the model's exclusive blobs are removed; blobs still referenced by another model are kept |
| Typical use | Hot/Cold tiering: cold disk, external drive, second NVMe | archiving a model outside the tree |

Destination layout is the same for every tree kind: `<dest>/<org>/<name>/`
(or `<dest>/<name>/` for a flat folder model). Folder models are copied as real
dereferenced files — the destination never contains symlinks. Moving a model
that is already a symlink to another drive **re-points** it: the data is moved,
the symlink is updated, nothing is copied twice. If a move is interrupted
(power loss, kill), the next start of the app cleans up the leftovers
automatically (`*.hfmove-*` artefacts and `.hf-move-journal.json` in the
destination), across every Hugging-Face-layout tree.

Note: `fsync` is deliberately **off** by default (speed); on a filesystem that
cannot store symlinks (NTFS, exFAT) the snapshot entries are materialised as
real copies and the `blobs/` folder is omitted, with a warning shown after the
move.

### Operations matrix

| Tree | Move (both styles) | Delete | Redownload |
|---|---|---|---|
| Hugging Face cache (`hf_cache`) | ✅ | ✅ | ✅ (partial / aborted models) |
| External HF cache (`hf_cache_external`) | ✅ | ✅ | ✅ |
| Unsloth Studio HF cache (HF hub layout) | ✅ | ✅ | ✅ |
| Unsloth models folder | ✅ | ✅ | — (not a Hugging Face cache) |
| LM Studio models | ✅ | ✅ | — |
| Models folder | ✅ | ✅ | — |
| Read-only tree (any kind) | 🚫 disabled | 🚫 disabled | 🚫 disabled |

Folder-layout trees have no shared-blob bookkeeping: Delete removes only the
selected model directory (measured real-file bytes are reported), symlinked
model directories default to **Unlink only**, and shared symlinks/hardlinks
across folder models produce a warning instead of refcount logic.

**Caveat — LM Studio / Unsloth and symlinks:** `Move & Symlink` keeps the
original model path usable for this app and for tools that follow directory
symlinks (Hugging Face libraries do). Some LM Studio / Unsloth versions may not
follow a symlinked model directory; for those, use **Prune & Move** to the
tool's own models folder, or add the destination as a tree (`+ Add tree`) and
point the tool at it.

## Deleting

**Delete Selected** is permanent — there is no trash. It always takes two steps:

1. A summary listing every model you selected (prefixed with its tree when the
   selection spans trees), the bytes that will be freed, and — for a model
   whose entry is a symlink to another drive — a choice per model: **Unlink
   only** (default: the data on the other drive stays) or **Unlink + delete
   target data**.
2. A confirmation gate: tick *I understand this is permanent* **and** type
   `DELETE` before the Delete button becomes clickable.

For Hugging Face trees, blobs shared with a model you did not select are kept,
and their `.refs` bookkeeping is rewritten to list only the surviving model.
Lock folders are removed only for the deleted model. `CACHEDIR.TAG`, the
`.huggingface-shared-blobs` marker and anything outside the tree root are never
touched. Folder trees simply remove the model directory.

## Redownloading incomplete models

Models on a **Hugging Face-layout tree** in state *partial* (leftover
`.incomplete` files / active locks) or *aborted* can be selected and resumed
with **Redownload Incomplete**. The app calls
`huggingface_hub.snapshot_download(repo_id, cache_dir, revision="main")` into
that tree's root, which resumes from the existing `.incomplete` files, shows
progress in the status bar, and rescans when done. Folder-layout models (Unsloth
models folder, LM Studio, models folder) have no `.incomplete` protocol and are
skipped with a status note (`Redownload is only available for Hugging Face
cache models`). A download already in flight cannot be aborted cleanly — Cancel
takes effect before the first model and between models; a model that is
interrupted stays resumable.

## Configuration

Settings live in `~/.config/hf-cache-analyst/config.json` (or under
`$XDG_CONFIG_HOME` if you set it). It is created on first close and holds the
cache trees (`cache_root_override`, `unsloth_models_path`,
`lmstudio_models_path`, `extra_roots`, `auto_roots`, `disabled_root_ids`), the
Hot and Cold paths, the last custom destination, the default move style, window
geometry/state and column widths.

- `File → Settings…` edits the paths (with live validation) and opens
  `Cache Trees…` for the tree list.
- `File → Import Configuration…` / `Export Configuration…` move the settings
  between machines as plain JSON (trees included).
- `File → Reset to Defaults` restores the defaults (your caches are never
  touched).

## Command line

```bash
./.venv/bin/hf-cache-analyst --scan-only                         # JSON scan of every discovered tree
./.venv/bin/hf-cache-analyst --scan-only --cache /path/to/hub    # one Hugging Face cache root
./.venv/bin/hf-cache-analyst --scan-only --root lmstudio:/data/lm/models
./.venv/bin/hf-cache-analyst --scan-only --no-auto-roots         # primary HF + configured user trees only
./.venv/bin/hf-cache-analyst --scan-only --cache /path/to/hub --root models:~/models
./.venv/bin/hf-cache-analyst --self-test                         # offscreen GUI smoke test, exit 0
```

- `--scan-only` never imports Qt and is strictly read-only — handy for
  scripting or for a quick look at what the scanner sees. Without `--cache` it
  scans **every discovered tree**; `--cache ROOT` scans that one Hugging Face
  cache root (the classic single-root behaviour).
- `--root KIND:PATH` (repeatable) adds a tree **for this run only** (never
  saved to the config). Kinds: `hf_cache` (`hf`), `hf_cache_external`
  (`hf_external`), `unsloth`, `lmstudio`, `models_folder` (`models`). A
  malformed value (missing `:`, unknown kind, empty path) exits with code 2.
  With `--cache`, `--cache` overrides the primary Hugging Face root and the
  `--root` trees are appended.
- `--no-auto-roots` turns off auto-detection (Unsloth / LM Studio) for this run;
  the primary HF root, `--root` trees and configured user trees are still
  scanned.
- `--self-test` prints `[self-test] roots=N root=… models=N complete=… …`
  plus one `[self-test]   root=… kind=… models=…` line per tree, and exits 0
  only when every enabled existing tree was scanned without failure.

The JSON from `--scan-only` keeps every original key (`cache_root` = primary HF
root, `real_root`, `mount`, `models`, `hub_blobs`, `total_unique_bytes`,
`total_logical_bytes`, `scanned_at`, `duration_s`, `warnings`, `read_only`,
`source`) and adds `roots` (one entry per tree); models carry `root_id`,
`root_kind` and `layout`, hub blobs carry `root_id`, and the totals sum every
tree. `docs/real-cache-scan.md` is an example report generated this way by
`scripts/report_real_cache.py` (it renders a "Cache trees" table, then the
per-model tables grouped by tree).

## Troubleshooting

- **The window does not appear / Qt complains about the `xcb` platform plugin**
  on Wayland or X11: install the Qt runtime libraries from the apt line above
  (`libxcb-cursor0` is the usual missing one), then start again. To force a
  platform: `QT_QPA_PLATFORM=xcb ./.venv/bin/hf-cache-analyst`.
- **The app does not start at all**: run it from a terminal to see the error —
  `./.venv/bin/hf-cache-analyst` — and re-run `./install.sh` (it repairs a
  half-installed `.venv`).
- **My cache is not where the app looks**: set `HF_HUB_CACHE=/path/to/hub`,
  choose the folder in `File → Settings…`, or add it with `+ Add tree`.
- **A tree is missing from the table**: auto-detected trees only appear when
  their directory exists; add it explicitly with `+ Add tree` → `Models
  folder…` / `Hugging Face cache…`, or un-hide it in `Manage trees…`.
- **"Cache root is on a read-only mount"**: move, delete and redownload are
  disabled for a read-only tree — that is intentional; remount it read-write
  to manage models there.
- **A tree shows a validation problem in `Manage trees…`** (missing, not a
  directory, nested): fix or remove the path; nested trees are kept but
  flagged because their models may overlap.
- A harmless `Fontconfig error: Cannot load default config file` on stderr in
  headless runs can be ignored.

## Known limits

- Folder-layout trees (Unsloth models folder, LM Studio, models folder) have
  no snapshot / commit history and no shared-blob refcounts; their state
  detection is heuristic (`*.incomplete`, missing weight files, unreadable
  dirs) and their quants come from filenames / `config.json`.
- `~/.lmstudio/hub/models` (LM Studio virtual metadata) is not scanned.
- Unsloth `studio.db` is read best-effort; if it is locked or missing the
  default models folder is used.
- Redownload is available only for Hugging Face-layout trees.
- Nested trees are allowed but flagged; duplicate models across trees are
  listed once (first tree wins) with a warning.

## Uninstall

```bash
./uninstall.sh
```

(or `./install.sh --uninstall`). This removes the app-grid launcher and the
`.venv/` folder. Your settings in `~/.config/hf-cache-analyst/` and, of course,
your Hugging Face cache are left alone. Delete that folder too if you want a
clean slate.

## Development

```bash
./.venv/bin/python -m pytest -q                      # full suite (offscreen, ~10 s)
./.venv/bin/python -m pytest -m slow -q              # end-to-end + edge-case matrix
./.venv/bin/python scripts/report_real_cache.py      # regenerate docs/real-cache-scan.md (read-only)
```

The live cache is never modified by the tests: every destructive test builds a
tiny synthetic cache under `tmp_path` (see `tests/conftest.py`).

## License

Apache License 2.0 — see [LICENSE](LICENSE).
