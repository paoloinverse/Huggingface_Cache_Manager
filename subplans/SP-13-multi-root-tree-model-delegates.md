# SP-13 — Multi-Root Tree Model, Proxy & Delegates

| Field | Value |
|---|---|
| **Wave** | 6 (Multi-tree UI, read-only) |
| **Milestones** | M11 |
| **Depends on** | SP-12 (and SP-05 tree/delegates contracts) |
| **Blocks** | SP-14, SP-15 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
Make the tree view show **one collapsible root node per cache tree** (Hugging Face cache, Unsloth Studio, LM Studio, external HF cache, models folder) with the same expand/collapse, scroll, tri-state selection and detail hierarchy as the existing single HF tree. Every model — HF-hub or folder layout — is selectable/checkable for operations. Pure model + proxy + delegates: no filesystem IO, no widgets.

## Read first
SP-05 (`tree_model.py`, `delegates.py` contracts), SP-11 (`ModelRoot`, `RootKind`, `LayoutKind`, `ModelEntry.root_id/root_kind/layout`), SP-12 (`scan_roots` output), master plan §5.1/§5.2.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/ui/tree_model.py` | `RootNode`; hierarchy Root → Org → Model → Details; per-root tri-state; key-based identity/check preservation; `set_root_filter`; root search/sort; folder-layout detail groups; stats per root |
| `src/hf_analyst/ui/delegates.py` | `KIND_COLORS`/`KIND_LABELS` + `PURPLE`; root-row painting in `StateBadgeDelegate`/`SizeDelegate`/`QuantDelegate`/`StorageDelegate`; folder-model chain/tier painting; no-op-safe |
| `tests/test_tree_model.py`, `tests/test_delegates.py` | updated single-root tests + multi-root fixture tests, model tester on multi-root scan |

## Requirements

### Hierarchy & columns
1. **Root level is always present**: `RootNode` (L0) → `OrgNode` (L1) → `ModelNode` (L2) → detail nodes (L3). One `RootNode` per `ModelRoot` in `scan.roots`, in scan order. Legacy scans with `scan.roots == []` synthesise exactly one root: `ModelRoot(id="hf-main", kind=RootKind.HF_CACHE, path=scan.cache_root, label="Hugging Face cache", layout=LayoutKind.HF_HUB, source=scan.source, exists=bool(cache_root and is_dir), model_count=len(models), total_unique_bytes=scan.total_unique_bytes, total_logical_bytes=scan.total_logical_bytes, read_only=scan.read_only, mount=scan.mount)` (no disk access — `exists` from path presence only; tree model never touches disk).
2. Columns stay **exactly 6** in the existing order (`Model / Node`, `State`, `Size`, `Quantizations`, `Storage & Symlinks`, `Target Path / Mount`). `headerData` unchanged.
3. `RootNode` data (all roles):
   - col 0 `DisplayRole`: `root.display_name` (e.g. `"Hugging Face cache"`, `"Unsloth Studio models"`, `"LM Studio models"`, `"External HF cache"`, `"Models folder"`); `ToolTipRole`: label, full path, real path (if different), kind, source rule, model count, layout, read-only, warnings/problems; `DecorationRole`: small colour swatch of `KIND_COLORS[root.kind]`; `UserRole`: `RootNode`; `ROOT_ID_ROLE = Qt.UserRole + 2`: `root.id`.
   - col 1: aggregate state of descendant models (worst severity: ABORTED > PARTIAL > UNKNOWN > COMPLETE; no models → `""`), `DisplayRole` = state label or `""`; tooltip counts.
   - col 2: `DisplayRole` = `format_bytes(root.total_unique_bytes)` when models exist else `""`; `SORT_ROLE` = int bytes; tooltip `N models · unique X · logical Y`.
   - col 3: `DisplayRole` = up to 3 distinct quant labels across models + `+N` (empty when none); tooltip full list; `SORT_ROLE` = model count.
   - col 4: `DisplayRole` = kind label (e.g. `"HF"`, `"HF ext"`, `"Unsloth"`, `"LM Studio"`, `"Models"`) + `" · RO"` when `root.read_only`; tooltip layout + read-only warning.
   - col 5: `DisplayRole` = `str(root.path or "")`; `ToolTipRole` = path, `mount.label`, discovery source, warnings/problems.
   - Flags: `ItemIsEnabled | ItemIsSelectable | ItemIsUserCheckable` (not editable); `CheckStateRole` on column 0 only.
4. `OrgNode`/`ModelNode`/details keep SP-05 semantics. For folder models (`ModelEntry.layout is not LayoutKind.HF_HUB`):
   - `ModelNode` still shows all 6 columns (state, sizes, quants, tier + chain summary, path/mount).
   - Detail children (`_build_model_children`): a single **`Files`** group (`DetailNode("Files", "files", tooltip="N file(s) in <model dir>")`) with `FileNode`s sorted by `rel_path` (same tooltips/chain labels as snapshot files), then `Problems` group when non-empty; `Shared blobs` group only when `m.shared_blobs` non-empty. HF-layout models keep the existing Snapshot → Files → Problems → Shared blobs order unchanged.
   - `OrgNode` for flat folder models (`org == ""`): key `"(models)"`; publisher/model models group under the publisher like HF orgs.
5. **Tri-state checkboxes**: `RootNode` check state computed (never stored) from all descendant models; `setData(CheckStateRole)` on a root sets every descendant model (Checked/Unchecked; `PartiallyChecked` never stored); org logic unchanged; `dataChanged` emitted for the changed model rows, their org rows and the root row column 0. Checking a root/org in one tree never affects models in another tree.
6. **Identity & checks**:
   - `model_key(model) -> tuple[str, str]` = `(model.root_id or "hf-main", model.repo_id or str(model.path))`.
   - `checked_models()` returns all checked models across roots in scan order (root order, then model order). New `checked_models_by_root() -> dict[str, list[ModelEntry]]` (ordered, only non-empty roots) and `checked_keys() -> list[tuple[str, str]]`.
   - `set_checked(repo_ids: Iterable[str])` (legacy) sets models whose `repo_id` matches across **all** roots; new `set_checked_keys(keys: Iterable[tuple[str, str]])` for exact per-root control; `check_models(predicate)` / `check_all()` / `clear_checks()` operate across all roots; `stats()` adds `by_root: dict[str, dict]` (`checked_count`, `total_models`, `checked_bytes`, `checked_exclusive_bytes`) while keeping the existing top-level keys aggregated across roots.
   - `set_scan()` preserves checks by `model_key` across rescans (unknown keys drop); emits reset as before.
7. **Lookup API**: `node_for(index)`; `index_for_key(key)`; `index_for_repo(repo_id)` (first match across roots, legacy); `index_for_root(root_id)`; `root_nodes -> list[RootNode]`; `root_ids() -> list[str]`; `models_in_root(root_id)`. `_by_repo` kept as first-match map for compatibility.
8. **Proxy (`CacheFilterProxy`)**:
   - `set_root_filter(root_id: str | None)` — `None` = all trees; when set, only the matching root subtree is accepted (root row accepted only if its id matches and it has an accepted descendant; empty roots are hidden in filter mode).
   - `set_search_text`: matches model/org text as before **plus** root `display_name`, kind value, label, path and source (searching `lmstudio` / `unsloth` / a path fragment matches the tree); recursive accept unchanged (root accepted when any descendant matches, org accepted when any descendant matches).
   - `set_state_filter` / `set_hide_filtered` unchanged; filter text with an active root filter composes (AND).
   - Sorting: root rows sort by `(kind order: HF_CACHE, UNSLOTH, LMSTUDIO, HF_CACHE_EXTERNAL, MODELS_FOLDER, label)` for string roles; `Size` sorts numerically by `total_unique_bytes`; `State` by aggregate severity; org/model sorting unchanged.
   - `stats()` on the model reflects checked models regardless of proxy filters (unchanged contract).

### Delegates
9. Palette additions in `delegates.py`: `PURPLE = "#9B59B6"`; `KIND_COLORS = {RootKind.HF_CACHE: BLUE, RootKind.HF_CACHE_EXTERNAL: CYAN, RootKind.UNSLOTH: ORANGE, RootKind.LMSTUDIO: PURPLE, RootKind.MODELS_FOLDER: "#7F8C8D"}`; `KIND_LABELS = {"hf_cache": "HF", "hf_cache_external": "HF ext", "unsloth": "Unsloth", "lmstudio": "LM Studio", "models_folder": "Models"}`.
10. `StateBadgeDelegate`: paints `RootNode`/`OrgNode` aggregate state pill from `data()` (same colours/text); no models → draw muted `"—"` (no pill); handles `None` data without raising.
11. `SizeDelegate`: for `RootNode` line 1 = `format_bytes(total_unique_bytes)`, line 2 = `"N model(s)"` (muted); `ModelNode`/`OrgNode` unchanged; `sizeHint` two lines.
12. `QuantDelegate`: for `RootNode` paints quant chips from `DisplayRole`/data (up to 3 + `+N`); empty → muted `"—"`; safe on `None`.
13. `StorageDelegate`: for `RootNode` paints the **kind chip** (`KIND_COLORS`), plus a cyan/grey `RO` chip when `root.read_only`, plus a small layout chip (`HF hub` / `models`) when room allows; for folder-layout `ModelNode`s paints tier pill + chain summary (`Real file` / `1-hop` / `Cascaded (N-hop)` / `Broken` / `Loop` / `Denied`) and the cyan `SYMLINKED` chip when `external_symlink`; HF models unchanged.
14. Every delegate: `paint()` must never raise when `index.data()` is `None` or a non-model/root index (e.g. detail rows); `option.state & QStyle.State_Selected` selection background first; offscreen `QImage` paint smoke for every root kind and folder layout.

## Acceptance criteria
- [ ] `QT_QPA_PLATFORM=offscreen pytest tests/test_tree_model.py tests/test_delegates.py -q` passes
- [ ] `QAbstractItemModelTester(..., Warning)` reports **no** warnings/failures for a multi-root `scan_roots` fixture (5 root kinds), for a legacy single-root scan (synthesised root) and for the live cache scan
- [ ] Top level rows == number of roots; each root has its org/model descendants; folder model shows `Files` group with FileNodes; HF model still shows `Snapshot <commit>` groups
- [ ] Checking a root checks all its models across orgs; unchecking one model makes root and org `PartiallyChecked`; checking a model in root A leaves root B untouched; checks survive `set_scan` by `(root_id, repo_id)` even when two roots share a repo id
- [ ] `set_root_filter(root_id)` hides other roots; search text `lmstudio` matches only the LM Studio root subtree; search `Q8_0` still matches models; state filter/hide mode unchanged
- [ ] `stats()` top-level aggregates across roots and `by_root` reports per-root checked counts/bytes
- [ ] Delegates paint roots of every kind, folder models and legacy scans without raising and change pixels (400×60 `QImage` smoke)
- [ ] Existing SP-05 behaviours preserved after updating tests for the new root level (documented in tracking.md as an intentional UI hierarchy change)

## Test plan
`test_tree_model.py`: fixture `multi_root_scan` (HF shared-blob model, Unsloth publisher+flat models, LM Studio models incl. PARTIAL, external HF cache, generic models folder); hierarchy/row counts; all roles for RootNode; tri-state root↔org↔model; cross-root independence; duplicate repo ids in two roots → distinct keys; `set_checked_keys`; `set_scan` check preservation and root-order changes; folder `Files` detail group; `index_for_key/index_for_root/index_for_repo`; proxy root filter, combined search+root filter, sort by size/state with roots; stats by root; legacy scan without `roots` synthesises one root; model tester on fixture + live scan (`realcache` marker).
`test_delegates.py`: paint smoke per root kind, folder model, RO root, empty root; sizeHint; palette constants; no-op on invalid/None indexes.

## Out of scope
Widgets/toolbar/chips/dialogs/context menus (SP-14), scanning/discovery (SP-11/12), operations (SP-14), CLI/docs (SP-15).

## Risks & notes
- **Root level always on**: this changes the top-level row count of the existing tree (orgs move one level down). SP-13 owns updating the SP-05/SP-06 tests; keep an explicit assertion that a legacy `CacheScan(cache_root=…)` still renders exactly one root with all orgs beneath.
- **Duplicate repo ids across roots** (e.g. same model in HF cache and an external HF cache) must be addressable independently: never key checks by repo_id alone; keep legacy `set_checked(repo_ids)` semantics documented (matches all roots).
- `set_scan` rebuilds nodes; never mutate nodes in place (SP-05 invariant). Expansion state lives in the view (SP-14), not the model.
- Keep the model free of IO — `RootNode` values come from `ModelRoot` only.
- Delegates must keep working when `option.widget is None` (offscreen tests) and on detail rows.

## Handoff
Log the final hierarchy/columns/colour table for the README (SP-15) and the `model_key`/check-preservation contract for SP-14.
