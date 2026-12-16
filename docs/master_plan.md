# Hugging Face Cache Analyst — Master Architectural & Implementation Plan

## 1. Executive Summary & Problem Statement

On Ubuntu 24.04 LTS and 26.04 LTS, the default Hugging Face Hub cache (`~/.cache/huggingface/hub`) resides on the user's `/home` partition, which is frequently constrained on NVMe/system drives. Worse, Hugging Face's content-addressed storage model introduces a complex web of symlinks:
- Real files mixed with relative symlinks pointing to `<repo>/blobs/<sha256>`.
- **Cascaded (nested) symlinks**, where a snapshot file symlinks to a repo blob, which in turn symlinks to a master/shared `blobs/` directory or an external mount.
- Non-standard user workarounds (bind mounts, symlinked root directories, manually moved folders).

**Goal:** Build a rock-solid, native Linux desktop application (**PySide6**) that inspects, visualizes, and safely manages Hugging Face caches—enabling effortless **Hot/Cold storage tiering**, **cascaded symlink resolution**, **incomplete download recovery**, and **safe deletion** without breaking Hugging Face's runtime expectations.

---

## 2. Technology Stack & Dependency Philosophy

Target Environment: **Ubuntu 24.04 LTS / 26.04 LTS** (Python 3.12+).  
Philosophy: **Standard-library first** for all filesystem, symlink, and mount operations; minimal, mainstream, actively maintained third-party dependencies (as of December 2026).

| Category | Module / Package | Status (Dec 2026) | Purpose |
| :--- | :--- | :--- | :--- |
| **GUI Framework** | `PySide6` (Qt 6.8+) | Mainstream, Official Qt | Native Linux UI, `QTreeView`, threading (`QThread`), dialogs, theming. |
| **HF Integration** | `huggingface_hub` | Mainstream, Official HF | Resuming/redownloading incomplete models (`snapshot_download`), validating repo IDs and cache conventions. |
| **Filesystem & Links** | `pathlib`, `os`, `stat`, `shutil` | Python Stdlib | Symlink chain traversal (`os.readlink`), inode/device checks (`os.stat`), cross-device safe copying. |
| **Mount Detection** | `/proc/mounts` + `os.path.ismount` | Linux / Python Stdlib | Detecting external drives, bind mounts, and filesystem boundaries (zero extra dependencies). |
| **Disk Space** | `shutil.disk_usage` | Python Stdlib | Checking free space on Hot/Cold/Custom destinations before initiating moves. |
| **Concurrency** | `PySide6.QtCore.QThread`, `QRunnable` | PySide6 | Non-blocking directory scanning, hash/size verification, file moves, and downloads. |
| **Config & Logging** | `json`, `dataclasses`, `logging`, `enum` | Python Stdlib | XDG-compliant configuration (`~/.config/hf-cache-analyst/config.json`) and structured logs. |
| **Optional (Nice-to-Have)** | `send2trash` | Mainstream | Optional fallback if user ever wants "Trash" instead of permanent delete (default remains permanent delete with double-confirmation). |

---

## 3. Core Architecture & Module Layout

```text
hf-cache-analyst/
├── README.md                  # User-facing overview & newbie-proof install guide
├── tracking.md                # Development progress, decisions, and bug tracker
├── requirements.txt           # Pinned minimal dependencies (PySide6, huggingface_hub)
├── install.sh                 # One-command Ubuntu setup + .desktop launcher creator
├── src/
│   └── hf_analyst/
│       ├── __init__.py
│       ├── main.py            # Application entry point & config autoload
│       ├── config.py          # Config dataclass, XDG paths, import/export JSON
│       ├── models.py          # Data structures (ModelEntry, SymlinkChain, CacheState)
│       ├── scanner.py         # Cache discovery, mount detection, symlink tracer, quant parser
│       ├── operations.py      # Move (Prune vs. Symlink), Delete, Redownload engines
│       ├── workers.py         # QThread workers with progress/cancel signals
│       └── ui/
│           ├── main_window.py # Main layout, toolbar, menus, status bar
│           ├── tree_model.py  # Custom QAbstractItemModel with tri-state checkboxes
│           ├── delegates.py   # Custom icons, color badges, storage tier pills
│           └── dialogs.py     # Settings (Hot/Cold), Move options, Double-Confirm Delete
└── tests/
    ├── test_scanner.py        # Synthetic cache trees with nested/broken symlinks
    └── test_operations.py     # Safe move/symlink/prune verification
```

---

## 4. Deep-Dive Technical Design

### 4.1 Cache & Environment Detection (`scanner.py`)
1. **Discovery Priority:**
   - Environment variables: `HF_HUB_CACHE` $\rightarrow$ `HF_HOME/hub` $\rightarrow$ `HUGGINGFACE_HUB_CACHE`.
   - Default fallback: `~/.cache/huggingface/hub`.
   - User-configured override (saved in `config.json`).
2. **Non-Standard Arrangement Detection:**
   - Parse `/proc/mounts` to map mountpoints, devices, and filesystem types (`ext4`, `btrfs`, `zfs`, `ntfs`, `nfs`, `smb`).
   - Check if the cache root itself is a **symlink** (`Path.is_symlink()`) or a **mountpoint** (`os.path.ismount()`).
   - Check if individual `models--*` directories are symlinks pointing to another drive (e.g., already moved to Cold Storage) or bind-mounted.
   - Flag read-only mounts immediately to disable destructive actions on them.

### 4.2 Symlink & Cascaded Symlink Tracer
To solve the core pain point of double-cascaded symlinks, every file inside `snapshots/<commit_hash>/` is traced step-by-step:

```python
# Conceptual trace algorithm
chain = []
current = file_path
visited = set()
while current.is_symlink():
    if current in visited:
        status = LinkStatus.LOOP
        break
    visited.add(current)
    raw_target = os.readlink(current)
    resolved_step = (current.parent / raw_target).resolve(strict=False)
    chain.append((current, resolved_step))
    current = resolved_step
```

- **Hop Count Classification:**
  - `0 hops`: Direct real file.
  - `1 hop`: Standard HF symlink (`snapshot -> repo/blobs/<hash>`).
  - `2+ hops`: **Cascaded symlink** (`snapshot -> repo/blobs/<hash> -> master/blobs/<hash>` or cross-drive).
  - **Broken**: Final target does not exist (`not current.exists()`).
  - **Cross-Device**: `os.stat(start).st_dev != os.stat(final_target).st_dev`.

### 4.3 Model State & Quantization Detection
- **Model States:**
  - `COMPLETE`: Valid `refs/main` (or snapshot), no `.incomplete` files in `blobs/`, zero broken symlinks, non-zero weight files.
  - `PARTIAL`: Presence of `*.incomplete` files in `blobs/` or `.locks/` with active/stale lock files.
  - `ABORTED / CORRUPTED`: Empty `snapshots/` directory, dangling/broken symlinks, missing `config.json` (for transformers) or truncated `.gguf`/`.safetensors` files.
- **Quantization Detection (Heuristic):**
  - **GGUF files:** Regex match on filenames (e.g., `Q2_K`, `Q3_K_M`, `Q4_K_M`, `Q5_K_S`, `Q6_K`, `Q8_0`, `IQ4_XS`, `F16`, `BF16`).
  - **Transformers / Safetensors:** Inspect `config.json` (lightweight JSON read) for `quantization_config` (`awq`, `gptq`, `bitsandbytes`, `fp8`, `exl2`) or `torch_dtype`.

### 4.4 Safe Move Engine (`operations.py`)
This is the most critical operational component. It must never lose data or leave broken symlinks.

#### Move Styles
1. **Prune & Move (Detach from HF Cache):**
   - Recreates `<destination>/<org>/<model_name>/` (honoring repository naming).
   - Resolves **all** symlinks (including cascaded 2+ hop symlinks) and copies the actual underlying target files cleanly into the destination.
   - Verifies file sizes (and optional SHA256 check) on the destination.
   - Removes the source `models--<org>--<model_name>` directory from the HF cache.
   - *Shared Blob Safety:* If a cascaded symlink pointed to a master `blobs/` directory outside the model folder, the engine **does not** delete the master blob unless a reference scan confirms no other model in the cache points to it.

2. **Move & Symlink (Transparent Hot/Cold Tiering):**
   - Recreates `<destination>/<org>/<model_name>/` (honoring repository naming).
   - Materializes the model's `blobs/`, `refs/`, and `snapshots/` cleanly inside `<destination>/<org>/<model_name>/` so that internal snapshot symlinks are clean, relative 1-hop links pointing to the model's own `blobs/` (flattening any nasty cascaded symlinks!).
   - Verifies integrity and free space before touching the source.
   - Atomically replaces `~/.cache/huggingface/hub/models--<org>--<model_name>` with a **single directory symlink** pointing to `<destination>/<org>/<model_name>`.
   - **Result:** Hugging Face (`transformers`, `diffusers`, `vllm`, `llama.cpp`, sub-agents) transparently reads the model from Hot or Cold storage with zero environment-variable hacks.

#### Pre-Flight Safety Checks
- Verify destination is writable.
- Verify `shutil.disk_usage(dest).free > model_actual_size * 1.05` (5% safety margin).
- Detect if moving a model that is *already* symlinked to another drive (handle re-pointing cleanly without duplicating data).

### 4.5 Redownload & Delete Engines
- **Redownload Incomplete Models:**
  - Uses `huggingface_hub.snapshot_download(repo_id=..., cache_dir=..., resume_download=True)` inside a `QThread`.
  - Streams progress to the UI status bar and allows cancellation.
- **Delete Selected Models (Double-Confirmation):**
  - **Step 1:** Summary dialog listing exact model names, total reclaimable GB, and whether any are symlinked externally (asking whether to delete *only the symlink* or *both symlink and target data*).
  - **Step 2:** Explicit confirmation gate (e.g., typing `DELETE` or checking an "I understand this is permanent" box before the final Delete button activates).

---

## 5. User Interface & Visual Design (PySide6)

### 5.1 Tree Structure (`QTreeView` + Custom `QAbstractItemModel`)
- **Columns:**
  1. `Model / Node` (with tri-state checkbox + status icon)
  2. `State` (Complete / Partial / Aborted)
  3. `Size (Actual / Apparent)`
  4. `Quantizations` (e.g., `Q4_K_M, Q8_0` or `FP16`)
  5. `Storage & Symlinks` (e.g., `Hot NVMe`, `Cold HDD`, `1-hop`, `Cascaded (2-hop)`)
  6. `Target Path / Mount`
- **Hierarchy:**
  - Level 0: **Organization / Namespace** (e.g., `meta-llama`, `Qwen`, `mistralai`) — checking selects all models under it.
  - Level 1: **Model Repository** (e.g., `Llama-3.3-70B-Instruct`) — selectable individually.
  - Level 2 (Expandable): **Snapshots / Quantization Files / Symlink Targets** — read-only inspection rows showing exact symlink chains (`snapshot -> blob -> master_blob`).

### 5.2 Icons & Color Coding
- **State Badges:**
  - 🟢 **Green (`#2ECC71`)**: Fully Downloaded & Healthy
  - 🟡 **Amber (`#F39C12`)**: Partial / `.incomplete` files detected
  - 🔴 **Red (`#E74C3C`)**: Aborted / Broken Symlinks / Corrupted
- **Symlink & Storage Indicators:**
  - 🔗 **Blue Chain**: Standard 1-hop HF symlink
  - ⛓️ **Orange Double-Chain**: Cascaded (2+ hop) symlink
  - 💾 **Cyan Drive Icon**: External Mount / Bind Mount detected
  - 🔥 **Hot Storage Badge** / ❄️ **Cold Storage Badge**: Automatically tagged when a model's resolved path sits inside the user's configured Hot or Cold directory.

### 5.3 Selection & Action Toolbar
- **Selection Controls:**
  - `[Select All]` | `[Unselect All]` | `[Select Incomplete / Aborted]`
  - `[Expand All]` | `[Collapse All]`
  - Search/Filter bar (filter by model name, quant, or state).
- **Action Buttons:**
  - `[Rescan Cache]`
  - `[Redownload Incomplete]` (enabled when incomplete models are selected)
  - `[Move to Hot 🔥]` | `[Move to Cold ❄️]` | `[Move Elsewhere...]`
  - **Move Style Toggle (Radio/Dropdown):** `Move & Symlink (Keep usable in HF)` vs. `Prune & Move (Detach)`
  - `[Delete Selected 🗑️]` (red accent, triggers double-confirmation)

### 5.4 Configuration Management
- **Default Path:** `~/.config/hf-cache-analyst/config.json` (autoloaded on startup).
- **Stored Settings:**
  - `cache_root_override` (optional)
  - `hot_storage_path`
  - `cold_storage_path`
  - `last_custom_move_dir`
  - `default_move_style` (`symlink` | `prune`)
  - `window_geometry` & column widths
- **File Menu:** `Import Configuration...` | `Export Configuration...` | `Reset to Defaults`.

---

## 6. Newbie-Proof Ubuntu 24.04 / 26.04 Install Instructions

Include these exact steps in `README.md` and automate them via `install.sh`:

1. **System Prerequisites (Qt6 Wayland/X11 support on Ubuntu):**
   ```bash
   sudo apt update
   sudo apt install -y python3 python3-venv python3-pip libxcb-cursor0 libegl1 libxkbcommon0
   ```
2. **Clone & Run Automated Installer:**
   ```bash
   git clone <repo-url> hf-cache-analyst
   cd hf-cache-analyst
   chmod +x install.sh
   ./install.sh
   ```
3. **What `install.sh` Does Automatically:**
   - Creates an isolated virtual environment at `.venv/`.
   - Upgrades `pip` and installs `PySide6` and `huggingface_hub` from `requirements.txt`.
   - Creates a desktop launcher at `~/.local/share/applications/hf-cache-analyst.desktop` so the user can launch it directly from the Ubuntu app grid without ever touching the terminal again.

---

## 7. Phased Implementation Roadmap

- **Phase 1: Core Scanner & Data Model**
  - Implement `scanner.py`, mountpoint detection, symlink chain tracer, state classifier, and quantization parser.
  - Write unit tests with synthetic nested/broken symlink fixtures.
- **Phase 2: PySide6 Tree UI & Configuration**
  - Build `main_window.py`, `tree_model.py` (tri-state checkboxes), `delegates.py` (icons/colors), and `config.py` (autoload + import/export).
- **Phase 3: File Operations Engine**
  - Implement `operations.py` (Prune & Move, Move & Symlink, Hot/Cold routing, Double-Confirm Delete) and `workers.py` (`QThread` + progress bar).
- **Phase 4: Redownload Integration & Polish**
  - Wire `huggingface_hub.snapshot_download` for incomplete models.
  - Add `install.sh`, `.desktop` file, and end-to-end testing on Ubuntu 24.04/26.04.

---

## 8. Notes & Template for `tracking.md`

The project's `tracking.md` file should serve as the single source of truth for progress, architectural decisions, and edge-case testing.

### Recommended `tracking.md` Structure

```markdown
# Project Tracking — Hugging Face Cache Analyst

## Current Status
- **Active Phase:** Phase 1 (Scanner & Symlink Engine)
- **Target OS:** Ubuntu 24.04 LTS / 26.04 LTS
- **Python / Qt:** Python 3.12+ / PySide6

## Milestone Checklist
- [ ] **M1:** Cache root auto-detection & `/proc/mounts` parser
- [ ] **M2:** Symlink & cascaded symlink tracer (loop-safe)
- [ ] **M3:** Model state (Complete/Partial/Aborted) & Quantization parser
- [ ] **M4:** PySide6 `QTreeView` with tri-state group selection
- [ ] **M5:** Config autoload + JSON Import/Export
- [ ] **M6:** Move Engine (Prune & Move + Move & Symlink + Hot/Cold)
- [ ] **M7:** Double-confirmation Delete Engine (symlink-aware)
- [ ] **M8:** Incomplete model Redownload worker (`huggingface_hub`)
- [ ] **M9:** Newbie-proof `install.sh` & `.desktop` launcher

## Architectural Decision Log (ADL)
| Date | Decision | Rationale |
| :--- | :--- | :--- |
| YYYY-MM-DD | Use `/proc/mounts` instead of `psutil` | Keeps dependencies minimal; native and reliable on Ubuntu. |
| YYYY-MM-DD | Flatten cascaded symlinks on Move & Symlink | Eliminates fragile 2-hop chains while keeping HF cache compatibility. |

## Edge Cases & Testing Matrix
- [ ] Broken symlink inside `snapshots/`
- [ ] Circular symlink loop (must not hang scanner)
- [ ] Cross-filesystem move (NVMe `ext4` -> External USB `ext4`/`ntfs`)
- [ ] Insufficient disk space on destination (must abort cleanly before copying)
- [ ] Deleting a model that is symlinked to Cold Storage (prompt: unlink only vs. delete target)
```