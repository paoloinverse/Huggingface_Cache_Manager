# HF Cache Analyst

A native Linux desktop app (PySide6 / Qt 6) that shows you what is really inside
your Hugging Face Hub cache (`~/.cache/huggingface/hub`), explains its symlinks,
and lets you move models between drives and delete them safely.

## What it does

- **Shows what is really on disk.** Every model in the cache with its state
  (complete / partial / aborted), its real size, its quantizations (`Q4_K_M`,
  `Q8_0`, …) and where its files actually live — following Hugging Face's
  symlinks, including the two-hop "cascaded" links of the `huggingface_hub` 1.x
  shared-blob layout, all the way to the real file on the real drive.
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

The app finds your cache automatically — first the path saved in Settings
(`cache_root_override`), then `HF_HUB_CACHE`, `HF_HOME/hub`,
`HUGGINGFACE_HUB_CACHE`, `XDG_CACHE_HOME/huggingface/hub`, and finally
`~/.cache/huggingface/hub`. The status bar shows which cache root was picked and
why (hover the path for the full tooltip).

The tree has three levels:

- **Organization** (e.g. `unsloth`) — ticking it selects all of its models.
- **Model** (e.g. `Qwen4-35B-A3B-GGUF`) — with columns for state, size
  (logical / shared / exclusive), quantizations, storage & symlinks, and target
  path.
- **Details** — expand a model to see every snapshot file with its symlink
  chain (`snapshot → blob → shared blob`), its problems and its shared blobs.

Colours and badges:

| Colour | Meaning |
|---|---|
| 🟢 Green | complete and healthy |
| 🟡 Amber | partial — `.incomplete` files or an active download lock |
| 🔴 Red | aborted — broken symlinks, missing snapshots, corrupted files |
| 🔵 Blue chain | a standard one-hop Hugging Face symlink |
| 🟠 Orange chain | a cascaded (two-or-more-hop) symlink through the shared blob store |
| 💾 Cyan | the model lives outside the cache root (symlinked model dir / bind mount) |
| 🔥 Hot / ❄️ Cold | the model sits inside the Hot or Cold path configured in Settings |

## Moving models

Select one or more models, then pick **Move to Hot**, **Move to Cold** or
**Move Elsewhere…**. The destination is the Hot / Cold path from
`File → Settings…` (or any folder you choose). Before anything is copied the
app checks that the destination is writable and has at least 5 % more free
space than the model needs.

Two move styles (toggle in the toolbar, default in Settings):

| | Move & Symlink (keep usable) | Prune & Move (detach) |
|---|---|---|
| Still works with `transformers` / `vllm` / `llama.cpp`? | **Yes** — the cache entry becomes a symlink to the new location | **No** — the model is no longer in the Hugging Face cache |
| Frees the cache entry? | No — `models--…` stays, as one symlink | **Yes** — `models--…` is removed from the cache |
| What is written | a flattened, self-contained copy of the model (`blobs/`, `refs/`, `snapshots/`) with clean one-hop links | the same flattened copy |
| Shared blobs | the shared blob store is not touched | the model's exclusive blobs are removed; blobs still referenced by another model are kept |
| Typical use | Hot/Cold tiering: cold disk, external drive, second NVMe | archiving a model outside the Hugging Face cache |

Moving a model that is already a symlink to another drive **re-points** it:
the data is moved, the symlink is updated, nothing is copied twice. If a move is
interrupted (power loss, kill), the next start of the app cleans up the
leftovers automatically (`*.hfmove-*` artefacts and `.hf-move-journal.json` in
the destination).

Note: `fsync` is deliberately **off** by default (speed); on a filesystem that
cannot store symlinks (NTFS, exFAT) the snapshot entries are materialised as
real copies and the `blobs/` folder is omitted, with a warning shown after the
move.

## Deleting

**Delete Selected** is permanent — there is no trash. It always takes two steps:

1. A summary listing every model you selected, the bytes that will be freed,
   and — for a model whose cache entry is a symlink to another drive — a choice
   per model: **Unlink only** (default: the data on the other drive stays) or
   **Unlink + delete target data**.
2. A confirmation gate: tick *I understand this is permanent* **and** type
   `DELETE` before the Delete button becomes clickable.

Blobs shared with a model you did not select are kept, and their `.refs`
bookkeeping is rewritten to list only the surviving model. Lock folders are
removed only for the deleted model. `CACHEDIR.TAG`, the
`.huggingface-shared-blobs` marker and anything outside the cache root are never
touched.

## Redownloading incomplete models

Models in state *partial* (leftover `.incomplete` files / active locks) or
*aborted* can be selected and resumed with **Redownload Incomplete**. The app
calls `huggingface_hub.snapshot_download(repo_id, cache_dir, revision="main")`,
which resumes from the existing `.incomplete` files, shows progress in the
status bar, and rescans when done. A download already in flight cannot be
aborted cleanly — Cancel takes effect before the first model and between
models; a model that is interrupted stays resumable.

## Configuration

Settings live in `~/.config/hf-cache-analyst/config.json` (or under
`$XDG_CONFIG_HOME` if you set it). It is created on first close and holds the
cache root override, the Hot and Cold paths, the last custom destination, the
default move style, window geometry/state and column widths.

- `File → Settings…` edits the paths (with live validation).
- `File → Import Configuration…` / `Export Configuration…` move the settings
  between machines as plain JSON.
- `File → Reset to Defaults` restores the defaults (your cache is never touched).

## Command line

```bash
./.venv/bin/hf-cache-analyst --scan-only                       # JSON scan of the discovered cache, exit
./.venv/bin/hf-cache-analyst --scan-only --cache /path/to/hub  # scan a specific cache root
./.venv/bin/hf-cache-analyst --self-test                       # offscreen GUI smoke test, exit 0
```

`--scan-only` never imports Qt and is strictly read-only — handy for scripting
or for a quick look at what the scanner sees. `docs/real-cache-scan.md` is an
example report generated this way by `scripts/report_real_cache.py`.

## Troubleshooting

- **The window does not appear / Qt complains about the `xcb` platform plugin**
  on Wayland or X11: install the Qt runtime libraries from the apt line above
  (`libxcb-cursor0` is the usual missing one), then start again. To force a
  platform: `QT_QPA_PLATFORM=xcb ./.venv/bin/hf-cache-analyst`.
- **The app does not start at all**: run it from a terminal to see the error —
  `./.venv/bin/hf-cache-analyst` — and re-run `./install.sh` (it repairs a
  half-installed `.venv`).
- **My cache is not where the app looks**: set `HF_HUB_CACHE=/path/to/hub` or
  choose the folder in `File → Settings…`.
- **"Cache root is on a read-only mount"**: move, delete and redownload are
  disabled for a read-only mount — that is intentional; remount it read-write
  to manage models there.
- A harmless `Fontconfig error: Cannot load default config file` on stderr in
  headless runs can be ignored.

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
./.venv/bin/python -m pytest -q                      # full suite (offscreen, ~6 s)
./.venv/bin/python -m pytest -m slow -q              # end-to-end + edge-case matrix
./.venv/bin/python scripts/report_real_cache.py      # regenerate docs/real-cache-scan.md (read-only)
```

The live cache is never modified by the tests: every destructive test builds a
tiny synthetic cache under `tmp_path` (see `tests/conftest.py`).

## License

Apache License 2.0 — see [LICENSE](LICENSE).
