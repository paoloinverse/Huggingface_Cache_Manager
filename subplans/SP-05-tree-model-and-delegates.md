# SP-05 — Tree Model & Delegates

| Field | Value |
|---|---|
| **Wave** | 2 (UI, read-only) |
| **Milestones** | M4 |
| **Depends on** | SP-04 |
| **Blocks** | SP-06 … SP-10 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
The data side of the main view: a `QAbstractItemModel` over `CacheScan` with the 3-level hierarchy and tri-state checkboxes, a filter/sort proxy, and item delegates that paint state badges, hop icons and hot/cold pills.

## Read first
Master plan §5.1 (columns + hierarchy), §5.2 (icons/colors). `00-index.md` contracts. SP-01 `models.py`.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/ui/tree_model.py` | `CacheTreeModel(QAbstractItemModel)`, `CacheFilterProxy(QSortFilterProxyModel)`, node classes |
| `src/hf_analyst/ui/delegates.py` | `StateBadgeDelegate`, `StorageDelegate`, `SizeDelegate`, `QuantDelegate`, palette constants |
| `tests/test_tree_model.py`, `tests/test_delegates.py` | model invariants via `QAbstractItemModelTester`, selection logic, filter tests, delegate `paint()` smoke on a `QImage` |

## Requirements

### Tree structure
1. Columns (exactly, in order): `0 Model / Node`, `1 State`, `2 Size`, `3 Quantizations`, `4 Storage & Symlinks`, `5 Target Path / Mount`. `headerData` returns these names horizontally.
2. Hierarchy:
   - L0 `OrgNode` — org/namespace (`unsloth`), aggregates: model count, summed logical size, worst state.
   - L1 `ModelNode` — repo name, all 6 columns filled from `ModelEntry`.
   - L2 `DetailNode`s (read-only) — groups in this order: `Snapshot <commit>` (one per commit) → child `FileNode`s (rel_path, chain label, size, quant, final target, hop tooltip listing `snapshot -> blob -> master blob` per hop); `Problems` group when `problems` non-empty; `Shared blobs` group listing blob path + refcount.
   - `index(row, col, parent)`, `parent()`, `rowCount()`, `columnCount() == 6`, `data()` for `DisplayRole`, `ToolTipRole`, `DecorationRole` (small colour swatch only; delegates do the real painting), `UserRole` (the underlying `ModelEntry`/node), `CheckStateRole` on column 0 only.
3. **Tri-state checkboxes**: only `OrgNode` and `ModelNode` are checkable (`ItemIsUserCheckable | ItemIsEnabled | ItemIsSelectable`); detail nodes are `ItemIsEnabled | ItemIsSelectable` only. `flags()` must not offer `ItemIsEditable`.
   - `setData(CheckStateRole)` on a model → sets that model; on an org → sets all its models; `Qt.PartiallyChecked` is never stored (only returned).
   - Parent recomputes: all children checked → `Checked`, none → `Unchecked`, mixed → `PartiallyChecked`; emit `dataChanged` for the org row's column 0 and for the changed rows.
4. API: `set_scan(scan: CacheScan)`, `scan -> CacheScan|None`, `checked_models() -> list[ModelEntry]`, `set_checked(repo_ids: Iterable[str])`, `check_models(predicate: Callable[[ModelEntry], bool])` (used by "Select Incomplete / Aborted"), `clear_checks()`, `check_all()`, `node_for(index) -> Node`, `index_for_repo(repo_id) -> QModelIndex`, `stats() -> dict` (checked count, checked bytes).
5. `beginResetModel/endResetModel` around `set_scan`; preserve previous check state by `repo_id` across rescans.

### Filter / sort proxy
6. `CacheFilterProxy` (subclass of `QSortFilterProxyModel`, `setRecursiveFilteringEnabled(True)`, `setAutoAcceptChildRows(False)`):
   - `set_search_text(str)`: case-insensitive substring against repo_id, org, `quantizations`, state name, and detail file names (so searching `Q8_0` matches the model and shows the matching files).
   - `set_state_filter(set[CacheState])`: empty set = all; used by "Select Incomplete / Aborted" to *highlight* (not hide) — hide-mode is a separate `set_hide_filtered(bool)` default False so unchecked items never vanish unexpectedly.
   - `filterAcceptsRow` must accept an org row if any descendant matches.
   - `sort(column, order)`: `Size` sorts numerically (sort role returns int for `SortRole == Qt.UserRole + 1`), `State` sorts by severity ABORTED > PARTIAL > UNKNOWN > COMPLETE, others locale-aware strings.
7. `stats()` must reflect **checked models regardless of filter**.

### Delegates
8. Palette constants in `delegates.py`: `GREEN="#2ECC71"`, `AMBER="#F39C12"`, `RED="#E74C3C"`, `BLUE="#3498DB"`, `ORANGE="#E67E22"`, `CYAN="#1ABC9C"`, plus `state_color(CacheState)` / `state_glyph()`.
9. `StateBadgeDelegate.paint`: rounded pill with the state colour, white text (`Complete` / `Partial` / `Aborted` / `Unknown`), 14 px font, respects `option.rect` and `option.state & QStyle.State_Selected` (draw selection background first). No emoji fonts required — draw text + shape with `QPainter` so the look does not depend on installed fonts.
10. `StorageDelegate.paint` for column 4: `HOT` → 🔥-like pill "HOT" (orange-red), `COLD` → "COLD" (blue), `OTHER` → grey "OTHER"; then hop label from `SymlinkChain.label` with a chain glyph: `1-hop` blue, `Cascaded (N-hop)` orange, `Broken` red, `Loop` red, `Real file` grey. If the model is `external_symlink` add a cyan "SYMLINKED" chip with tooltip "model dir is a symlink → <target>".
11. `SizeDelegate.paint`: `"12.3 GiB"` on line 1, `"shared 4.1 GiB"` (muted, only when > 0) on line 2. `sizeHint` accounts for two lines.
12. `QuantDelegate.paint`: chips for up to 3 quantizations + `"+N"`; `primary_quant` bold.
13. Every delegate must be a no-op-safe painter: never raise when `index.data()` returns `None`; must handle `QStyleOptionViewItem` without a widget (offscreen tests).

## Acceptance criteria
- [ ] `QT_QPA_PLATFORM=offscreen pytest tests/test_tree_model.py tests/test_delegates.py -q` passes
- [ ] `QAbstractItemModelTester(model, QtTest.QAbstractItemModelTester.FailureReportingMode.Warning)` reports **no** warnings/failures for a `CacheScan` from `shared_blob_cache` and from the live cache
- [ ] Checking an org sets all its models; unchecking one model turns the org `PartiallyChecked`
- [ ] Filter text `Q8_0` leaves the matching org/model rows visible
- [ ] Delegate `paint()` on a 400×60 `QImage` for each state/tier combination does not raise and changes pixels

## Test plan
`test_tree_model.py`: row/column counts on a 2-org fixture; `data()` for all roles; tri-state propagation up and down; `checked_models` ordering; `set_scan` preserves checks; `check_models(lambda m: m.state != COMPLETE)`; sort by size numeric; proxy filter recursive accept; model tester on live cache scan (marker `realcache`).
`test_delegates.py`: paint smoke per state and tier; `sizeHint` heights; `format_bytes` used in text.

## Out of scope
`QTreeView` wiring, toolbar, dialogs (SP-06). Any filesystem access.

## Risks & notes
- Do **not** use emoji glyphs for the critical state indicators: headless environments lack emoji fonts and tests would render tofu. Paint shapes; put the emoji only in tooltips if desired.
- `QAbstractItemModelTester` catches the classic tri-state/`dataChanged` bugs — make it part of the acceptance run.
- Model must be fully rebuilt on each scan; do not mutate nodes in place.

## Handoff
Screenshot-free description of columns/colors appended to `tracking.md` for the README (SP-10).
