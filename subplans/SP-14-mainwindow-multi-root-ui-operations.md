# SP-14 — Main Window Multi-Tree UI, Dynamic Tree Controls & Per-Root Operations

| Field | Value |
|---|---|
| **Wave** | 6 (Multi-tree UI + operations) |
| **Milestones** | M12 |
| **Depends on** | SP-13, SP-08, SP-09 |
| **Blocks** | SP-15 |
| **Status** | 📋 Planned |

## Goal
Put the multiple cache trees into the running application: a worker scan over all roots, a dynamic **tree bar** with one filter chip per tree + an **Add tree** button, a **Manage Trees** dialog, root context-menu actions, and root-aware Move / Delete / Redownload / journal recovery so every tree behaves like the main HF cache for browsing **and** operations — safely.

## Read first
SP-11 (config fields, `discover_roots`, `ModelRoot`), SP-12 (`scan_roots`), SP-13 (RootNode tree API, `model_key`, `checked_models_by_root`), SP-06/SP-07 (MainWindow, workers), SP-08/SP-09 (operations). `00-index.md` contracts.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/ui/main_window.py` | multi-root scan via `scan_roots`, root chips bar (`+ Add tree`, dynamic chips), root context menu, expanded-root preservation, multi-root status/tooltip, root-aware Move/Delete/Redownload/journal recovery, per-root read-only gating, empty state |
| `src/hf_analyst/ui/dialogs.py` | `RootsDialog` (manage trees: list/add/remove/enable/browse/override/auto-detect, `apply_to_config()`, `validation_issues()`); `SettingsDialog` gains a `Cache Trees…` button; Move/Delete dialogs show root labels when >1 root |
| `src/hf_analyst/workers.py` | `ScanWorker` multi-root mode (`roots`/config → `scan_roots`, per-root progress, cancel between roots); `TaskRunner.submit_scan(cache_root=None, config=None, *, roots=None)` backward compatible |
| `src/hf_analyst/operations.py` | folder-layout support in `preflight_move`/`plan_move`/`execute_move` and `plan_delete`/`execute_delete`; `DeleteBatchResult`; root-aware helpers |
| `tests/test_main_window.py`, `tests/test_dialogs.py`, `tests/test_workers.py`, `tests/test_folder_ops.py` (new) | UI + worker + operations tests |

## Requirements

### A. Multi-root scan & tree UI
1. **Scan pipeline**: `MainWindow._do_scan()` submits `scan_roots(roots=None, config=self._config)` via the scan pool (`ScanWorker` multi-root; keep the `cache_root` single-root path for `--cache`/tests). Progress: `progress(done, total, "scanning <label>")` → progress bar percent `int(done/total*100)` (indeterminate when total unknown), status message; cancel checked between roots; `apply_scan(scan)` receives the merged `CacheScan` (with `roots`). Existing scan seam tests updated; `window.start_scan()` unchanged for callers.
2. **Dynamic tree bar** (new widget row above the tree, below the filter toolbar; expose as `window.tree_bar` / `window.root_chips` / `window.btn_add_tree`):
   - `All trees` chip + one chip per root in `scan.roots` order, rebuilt on every `apply_scan` (roots added/removed → chips appear/disappear dynamically). Chip text `"<label> (<N>)"` with a kind colour dot (`KIND_COLORS`), tooltip = path + source + model count + RO/warnings; missing root chip greyed with warning tooltip; RO root shows `" · RO"`.
   - Single-select toggle behaviour: clicking a root chip sets `proxy.set_root_filter(root_id)`; clicking `All trees` clears it (`None`); active chip visually checked; chips stay usable while busy except disabled during destructive op? (filtering is read-only — keep enabled).
   - **`+ Add tree`** button (`QToolButton` with `QMenu`): entries `Hugging Face cache…`, `Models folder…`, `Unsloth Studio models…`, `LM Studio models…`; each opens `QFileDialog.getExistingDirectory(self, …)`; accepting calls `add_root(kind, path)` → normalise path, reject duplicate realpath with status message `"Tree already added"` (and focus that chip), persist into `config` (`extra_roots`, or `unsloth_models_path`/`lmstudio_models_path` override for those two kinds when no override yet), `config.save()`, then `start_scan()` → new root node + chip appear.
   - **`Manage trees…`** action/button opens `RootsDialog`.
   - Empty/missing roots: chips for missing roots remain visible (warning style) but the tree shows the empty-state page only when **no root exists at all**; otherwise the tree is shown (roots with 0 models render as root rows with `0 models` and a hint in the tooltip). Empty-state text mentions `+ Add tree` and `File → Settings…`.
3. **Root context menu** on the tree (`customContextMenuRequested`): on a `RootNode` row → `Rescan`, `Copy path`, `Edit path…` (user roots/overrides; opens directory picker and updates config), `Remove tree` (user/extra roots: removes from `extra_roots`/clears override; auto roots: `Hide tree` → adds id to `disabled_root_ids`); all trigger `config.save()` + `start_scan()`. On model/org rows keep existing behaviour (none/standard).
4. **Expansion preservation**: track expanded root ids (view `expanded`/`collapsed` signals or snapshot before `set_scan`); after a rescan restore them and by default expand every root row on first load (so orgs/models are immediately visible like the old top-level list); `Expand All`/`Collapse All` operate on the whole tree; roots remain individually collapsible/expandable; tree scrolls as before (`QTreeView`).
5. **Status bar**: root label becomes `"<N> trees · <primary path>"` (elided) with a tooltip listing every root: label, path, discovery rule, model count, RO; `N models · X checked · Y GiB checked` and state counts aggregate across roots; scan time = total; per-root summary available in the tooltip; read-only message if any root is read-only (and destructive actions gated per model/root).
6. **Action gating** (`_update_action_states`): compute from checked models + their `ModelRoot.read_only`:
   - `Move …` / `Delete Selected`: enabled iff ≥1 checked model on a writable root.
   - `Redownload Incomplete`: enabled iff ≥1 checked PARTIAL/ABORTED model whose root `layout is HF_HUB` and not read-only.
   - `Select All` / `Unselect All` / `Select Incomplete / Aborted`: operate across all roots.
   - If the user tries an action while only read-only models are checked (or non-HF models for redownload), show the status message explaining why (no worker started). Legacy single-root `scan.read_only` fallback kept.
7. **RootsDialog** (`dialogs.py`, offscreen-testable, no modal `exec()` inside `apply_to_config()`):
   - Table/list rows built from `discover_roots(config)` + config: columns Enabled checkbox · Kind (label) · Label (editable line edit) · Path (`QLineEdit` + `Browse…`) · Source (`auto · <rule>` / `user` / `override`) · Status (`found`, `missing`, `not a dir`, `read-only`, `N models`) · `Remove`/`Reset` button.
   - `Add…` button: kind picker (`QComboBox`) + `Browse…` → appends a user row; `Remove` on auto rows adds id to `disabled_root_ids`; on user rows removes from `extra_roots`/clears override; editing path on an auto Unsloth/LM Studio row sets the corresponding override field; `Reset` clears override/disabled state; `Auto-detect trees` checkbox bound to `config.auto_roots`.
   - `validation_issues() -> list[str]` uses `roots.validate_roots()`/`validate_root()` (missing, not dir, duplicates, nested, invalid kind); shown in an amber label.
   - `apply_to_config() -> list[str]` writes `extra_roots`, `unsloth_models_path`, `lmstudio_models_path`, `disabled_root_ids`, `auto_roots`; never touches the filesystem; returns validation messages. OK → apply + `config.save()` + `apply_config()` (rescan). `SettingsDialog` gets a `Cache Trees…` button opening it (existing Settings fields untouched).
8. **Move/Delete dialogs**: when checked models span >1 root, `MoveDialog`/`DeleteDialog` show a root label per model (grouped or prefixed `"<root label>: <repo>"`), sizes summed across roots, delete dialog notes per-root shared-blob rules and that folder models have no shared-blob refs; single-root rendering unchanged (tests keep passing).

### B. Root-aware operations (`operations.py`)
9. **Root resolution**: `root_for_model(scan, model)` (SP-11); `preflight_move(model, dest_root, style, scan, config)` resolves the model's root from `scan.roots` by `model.root_id` (fallback: legacy `scan.cache_root` for HF models without root tags). Add `MovePlan.root_kind`/`MovePlan.layout` (or read from model; append-only) and log them in the journal.
10. **Move — folder layouts** (`model.layout is not LayoutKind.HF_HUB`):
    - Destination: `<dest_root>/<org>/<name>` when `org` non-empty else `<dest_root>/<name>` (same `build_destination_dir` rules, traversal rejected).
    - Flatten into a self-contained folder: copy every file in `model.files` as a real file at `<dest>/<org>/<name>/<rel_path>` (symlinks dereferenced; 8 MiB streaming copy, progress, cancel between chunks/files, `.part` + `os.replace` per file, mtime preserved); write journal `.hf-move-journal.json` in the destination as for HF.
    - `SYMLINK` style: after verify, replace the source model dir with a symlink to the destination (same atomic rename + temp-symlink `os.replace` dance as SP-08; source may be inside a models folder — LM Studio/Unsloth usually follow directory symlinks; warn in the dialog/README). `PRUNE` style: remove the source model dir only (never follow symlinks; `_rmtree_no_follow`); no HF hub refs/locks/blob GC for folder roots (they have none).
    - `is_repoint` for an already-symlinked folder model: same as HF re-point (update symlink, move target if destination differs).
    - Preflight: same `MoveBlocked` codes (`read_only_source` via the model's root/mount, `dest_*`, `insufficient_space` 1.05×, `source_missing`, `no_files`, `same_path`); `total_bytes` = sum of real file sizes to copy (dedupe shared/hardlinked files once per model; for a shared file across models the first move copies, later model plans recompute).
    - `verify_tree`: destination files exist with equal size; no symlinks created inside the destination (flattened); journal removed on success; rollback identical to SP-08.
11. **Delete — folder layouts**: `plan_delete(models, include_target=False, *, delete_targets=None, cache_root=None)`:
    - `cache_root` is the **group's root path** (SP-14 passes `root.path` per root group). Models with `layout is not HF_HUB`: `external_symlink` → `unlink_only` (0 bytes) unless `include_target`/`delete_targets` → `unlink_and_target` (bytes = measured target regular-file bytes); normal dir → `delete_dir` (`bytes_freed` = measured regular-file bytes of the model dir, symlinks 0; no blob index, no `.refs`, no `.locks`); shared files across models (hardlinks/symlinks): deleting one model only removes its own dir; if another model's file points into it, it becomes broken — record a warning and keep `kept_shared_blobs` empty (documented limitation; preflight warns if any file is shared via hardlink with another model and refuses unless it is a symlink outside? define: hardlinked shared files are not removed from the other model's dir since we only unlink directory entries; bytes freed measured as directory entries removed).
    - `execute_delete`: path authorisation uses the plan's `cache_root` as before — model dir must be strictly under it (or the recorded unlink target); never follow symlinks (`delete_dir` on a symlink → unlink); no hub blob/refs/locks logic for folder models; read-only via `model.read_only`/live `MountTable.is_read_only(cache_root, model path, target)`; hard `confirmed is True` gate unchanged.
    - New `DeleteBatchResult(deleted_models, freed_bytes, removed_blobs, kept_shared_blobs, warnings, errors, results)` — aggregate of per-root `DeleteResult`s (UI uses it; existing `DeleteResult` contract unchanged).
12. **Redownload**: only HF-layout roots (`root.layout is HF_HUB`). `_on_redownload` filters checked PARTIAL/ABORTED to HF roots; non-HF checked models are skipped with a status note; groups by root and calls `redownload_many(ids, root.path, ...)`; aggregates `RedownloadBatchResult`; if no eligible model → status message `"Redownload is only available for Hugging Face cache models"` and no worker. Folder models have no `.incomplete` download protocol.
13. **Journal recovery**: `_recover_interrupted_moves()` iterates all enabled HF-layout roots (`discover_roots(self._config)` / `scan.roots` when available) × configured destination roots (`hot_storage_path`, `cold_storage_path`, `last_custom_move_dir`) and calls `recover_journal(root.path, dest)`; aggregate actions; never raises; skipped entirely when no destination roots are configured (unchanged SP-10 behaviour).
14. **Operation routing in MainWindow**:
    - `_on_move`: group `checked_models()` by root (`group_models_by_root`), validate writable roots, build `MoveRequest` per group; run sequentially inside one `start_operation`; progress messages include root label; after-hook rescans all roots; status `Moved N model(s), X in Y.Y s`; errors/warnings surfaced as before.
    - `_on_delete`: group by root; per group `plan_delete(group, delete_targets=…, cache_root=root.path)` → `execute_delete(plan, confirmed=True, …)`; aggregate `DeleteBatchResult`; errors/warnings collected; rescan; read-only roots' models are blocked/reported (never silently skipped).
    - All ops still serialized on the single op pool; cancel token checked between models/roots; busy gating unchanged.
15. **ScanWorker / TaskRunner**: `ScanWorker(cache_root=None, config=None, *, roots=None)` — when `cache_root` is not None → legacy single-root `scan_cache(cache_root, config)`; otherwise → `scan_roots(roots, config=config)` with per-root progress (`progress(done, total, "scanning <label>")` mapped by the worker to percent) and cancel before/between/after (mid-scan cancel drops the result and emits `cancelled()`); `TaskRunner.submit_scan(cache_root=None, config=None, *, roots=None)` unchanged for existing callers. `_start_scan` in MainWindow calls `submit_scan(None, self._config)` for multi-root.

## Acceptance criteria
- [ ] `QT_QPA_PLATFORM=offscreen pytest tests/test_main_window.py tests/test_dialogs.py tests/test_workers.py tests/test_folder_ops.py -q` passes
- [ ] Multi-root scan in MainWindow (fake/synthetic roots): tree shows one root row per tree; chips created for every root; clicking a chip filters; `All trees` restores; a root added via `+ Add tree` appears as a new chip **and** new tree root after rescan (dynamic addition); removing/hiding a root removes/hides both
- [ ] `RootsDialog`: add/browse/remove/enable/override round-trips into `Config`; `validation_issues()` reports missing/duplicate/nested; `apply_to_config()` touches no files; OK triggers rescan; `SettingsDialog` button opens it (offscreen)
- [ ] Root context menu: Rescan, Copy path, Edit path, Remove/Hide work and persist; expanded root ids preserved across rescan
- [ ] Status bar shows aggregate counts + per-root tooltip; read-only root shows RO chip and disables Move/Delete/Redownload for its checked models with a status message; redownload ignores non-HF models with a message
- [ ] Move on an LM Studio / generic folder model: `SYMLINK` → destination `<dest>/<publisher>/<model>/…` real files, source path is a symlink, rescan shows COMPLETE + external_symlink + tier; `PRUNE` → source dir gone, destination complete; HF model move behaviour unchanged (SP-08 tests still pass)
- [ ] Delete on a folder model: `delete_dir` removes only that model dir, `freed_bytes` == sum of regular file sizes, other roots/models untouched; `unlink_only` vs `unlink_and_target` for an external-symlinked folder model; path outside root / stale plan / missing confirm still blocked; HF shared-blob delete tests still pass
- [ ] Redownload: only HF-root checked partial/aborted models are downloaded (mocked `snapshot_download`), per root cache_dir; non-HF models skipped with note
- [ ] Startup recovery sweeps every HF root × destination roots; unchanged when no destinations configured
- [ ] Existing single-root UI tests updated for the root level/chips pass; live cache read-only smoke shows the real HF root with 4 models and no mutation

## Test plan
`test_main_window.py`: multi-root fixture apply_scan → root rows/chips; chip click → proxy root filter; add-root flow with monkeypatched `QFileDialog.getExistingDirectory` → config saved, rescan called, chip added; remove/hide root flow; context menu action handlers called directly; expansion preservation; status/tooltip text; action enable matrix across roots/RO/layouts; move/delete/redownload handlers group by root and call operations with per-root `cache_root` (monkeypatch/spy + real tmp fixtures); empty-state page only when no root exists; legacy single-root scan still renders.
`test_dialogs.py`: `RootsDialog` rows from synthetic config/home, add/remove/edit/browse/override/reset, validation label, apply_to_config round-trip, no fs writes; `SettingsDialog` Cache Trees button; Move/Delete dialogs root grouping labels.
`test_workers.py`: `ScanWorker` multi-root progress/cancel/finish; legacy single-root `cache_root` path; `submit_scan` signature compatibility.
`test_folder_ops.py`: folder move plan/execute both styles, repoint, rollback, cancel, insufficient space, read-only; folder delete plan/execute (delete_dir, unlink_only, unlink_and_target, shared hardlink warning, path guards, confirm gate, read-only), `DeleteBatchResult` aggregation; HF paths unchanged.

## Out of scope
Discovery/config/scanning internals (SP-11/12), tree model/delegates (SP-13), CLI/README/e2e/perf (SP-15).

## Risks & notes
- **Path authorisation for folder roots** is the critical safety change: `execute_delete` must only accept model dirs strictly under that plan's `cache_root` (the group's root), never `/` or an ancestor, and never follow symlinks; `unlink_and_target` only for recorded targets matching the symlink's actual target (same rules as SP-09).
- **Symlinked folder models**: LM Studio / Unsloth may or may not follow directory symlinks; `Move & Symlink` keeps the original path usable for our scanner and most tools, but document the caveat. `Delete` default for a symlinked folder model is `Unlink only` (data kept).
- **Folder move of hardlinked/shared files**: copy resolved content (flatten) so the destination is self-contained; never hardlink across filesystems; if two models share a file via hardlink, moving both copies twice (safe, larger) — warn in plan.
- **Do not break single-root callers**: `--cache`, legacy `CacheScan` fixtures, `submit_scan(cache_root, config)` and `scan_cache` stay functional; root level/chips are additive.
- Dynamic UI: rebuilding chips on every scan must delete old widgets (`deleteLater`) and keep object names stable for tests (`chip_root_<id>`, `btn_add_tree`, `btn_manage_trees`).
- Never call modal `QMessageBox.exec()` in `--self-test`/offscreen paths (existing `_show_error` seam).

## Handoff
Log the exact UI element names, chip/menu structure, operation routing table (kind × move/delete/redownload), safety rules for folder delete/move and any LM Studio/Unsloth symlink caveats in `tracking.md` (ADL-48/49) for SP-15 README.
