# SP-06 — Main Window, Dialogs & App Entry Point

| Field | Value |
|---|---|
| **Wave** | 2 (UI, read-only) |
| **Milestones** | M5 |
| **Depends on** | SP-05 |
| **Blocks** | SP-07 … SP-10 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
Assemble the real application window: tree view + toolbar + filter + status bar + menus, the Settings dialog (Hot/Cold paths), the move/delete dialog shells, config autoload/persistence, and `main.py`. Scanning runs synchronously here (the worker thread arrives in SP-07) but behind a `run_scan()` seam so SP-07 can swap it.

## Read first
Master plan §5.3 (toolbar/actions), §5.4 (config), §6. `00-index.md` contracts.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/main.py` | `main(argv=None) -> int`: `QApplication`, app name `HF Cache Analyst`, desktop file name `hf-cache-analyst`, `QApplication.setStyle("Fusion")`, load config, show `MainWindow`, `app.exec()`; flags `--scan-only` (headless JSON dump to stdout, exit), `--self-test` (offscreen: build window, scan, close after 800 ms, exit 0) |
| `src/hf_analyst/ui/main_window.py` | `MainWindow(QMainWindow)` |
| `src/hf_analyst/ui/dialogs.py` | `SettingsDialog`, `MoveDialog`, `DeleteDialog` (two-step), `AboutDialog`, `ProblemsDialog` |
| `tests/test_main_window.py`, `tests/test_dialogs.py`, `tests/test_main_cli.py` | offscreen GUI tests |

## Requirements

### MainWindow
1. Layout: `QTreeView` central widget (model = `CacheFilterProxy` over `CacheTreeModel`); `QToolBar` "Main" with actions in this order: `Rescan Cache`, separator, `Select All`, `Unselect All`, `Select Incomplete / Aborted`, separator, `Expand All`, `Collapse All`, separator, `Redownload Incomplete`, `Move to Hot`, `Move to Cold`, `Move Elsewhere…`, `Delete Selected`, separator, move-style toggle.
2. Search `QLineEdit` in a second toolbar row (placeholder `Filter by model, quant or state…`, `setClearButtonEnabled(True)`), 150 ms debounce timer → `proxy.set_search_text`.
3. Move-style toggle: `QComboBox` or two radio `QAction`s labelled `Move & Symlink (keep usable)` / `Prune & Move (detach)`; bound to `config.default_move_style` and persisted on change.
4. Status bar widgets: cache root label (elided, tooltip = real path + discovery rule), `N models · X checked · Y GiB checked`, last scan time, state counts (`3 ✓ 1 ! 0 ✗`), `QProgressBar` hidden until a worker runs.
5. Selection-dependent enabling: `Redownload Incomplete` enabled iff ≥1 checked model has state PARTIAL/ABORTED; `Move …` and `Delete Selected` enabled iff ≥1 checked model; `Delete` styled with red accent (`QPalette`/stylesheet on the action's button widget).
6. Menu bar: `File` → `Import Configuration…`, `Export Configuration…`, `Reset to Defaults`, separator, `Settings…`, `Quit`; `View` → `Expand All`, `Collapse All`, `Refresh`; `Help` → `About`.
7. Config wiring: on startup load config (warnings shown via status bar message), apply `window_geometry`/`window_state` (`QByteArray.fromBase64`) and `column_widths`; on `closeEvent` store geometry/state/widths back and `config.save()` (errors → non-fatal message box). Settings dialog changes → `apply_config()` → rescan (tier labels change).
8. `run_scan()` seam: `self._start_scan()` calls `self._do_scan()` directly for now; SP-07 replaces the body. Show `QApplication.setOverrideCursor(Qt.WaitCursor)` while scanning (or leave that to SP-07).
9. Empty-state page: when cache root missing, the tree area shows a centred label explaining what to do (`File → Settings…`), not an empty table.
10. Tooltips on columns: full path, mount (`ext4 on /dev/nvme1n1p1`), read-only warning, symlink chain hops.

### Dialogs
11. `SettingsDialog` (QDialog + QFormLayout): cache root override, hot path, cold path — each `QLineEdit` + `Browse…` (`QFileDialog.getExistingDirectory`) + `Clear`; live validation label listing `config.validate()` problems (amber) and a note that read-only mounts disable move/delete; OK/Cancel; OK calls `config.save()`.
12. `MoveDialog`: radio destination (`Hot 🔥` / `Cold ❄️` / `Elsewhere…` + path picker), radio style (default from config), summary label (`N models, X GiB to copy, free space on destination: Y GiB`), OK disabled when destination invalid or free space < 1.05 × size; returns `MoveRequest(models, dest_root, style)`.
13. `DeleteDialog` — **two steps in one dialog** (stacked pages): page 1 lists exact model names, total reclaimable bytes, and for every `external_symlink` model a per-model choice `Unlink only` / `Unlink + delete target data` (default `Unlink only`), plus a note about shared blobs kept by refcount; `Continue` → page 2 with an `I understand this is permanent` checkbox **and** a `QLineEdit` requiring the word `DELETE` (enabled state driven by both); `Delete` button returns `DeleteRequest(plan, confirmed=True)`. Nothing is deleted by the dialog itself.
14. `ProblemsDialog`: table of `ModelEntry.problems` for the checked models.
15. All dialogs must be constructible and testable offscreen (`QT_QPA_PLATFORM=offscreen`), no modal `exec()` inside testable helpers — separate `exec()` from pure `result()` builders.

## Acceptance criteria
- [ ] `QT_QPA_PLATFORM=offscreen pytest tests/test_main_window.py tests/test_dialogs.py tests/test_main_cli.py -q` passes
- [ ] `QT_QPA_PLATFORM=offscreen .venv/bin/python -m hf_analyst --self-test` exits 0 in < 5 s
- [ ] `.venv/bin/python -m hf_analyst --scan-only --cache <tmp cache>` prints valid JSON with `models` array, exit 0; without `--cache` uses discovered root
- [ ] `QT_QPA_PLATFORM=offscreen .venv/bin/python -m hf_analyst` with the live cache shows 4 models in the tree (assert via `--self-test` log line `models=4`)
- [ ] Settings dialog round-trips hot/cold paths through `config.save()`

## Test plan
`test_main_window.py`: construct with `classic_cache` scan (inject via `window.apply_scan(scan)`); action enabled-states for each selection combination; `Select All`/`Unselect All`; `Select Incomplete / Aborted` on `partial_cache`+`broken_cache`; filter box narrows rows; move-style toggle persists to config file; geometry save/restore.
`test_dialogs.py`: settings validation labels; move dialog OK-disabled without space (monkeypatch `shutil.disk_usage`); delete dialog step gating (button disabled until `DELETE` typed + checkbox); delete dialog external-symlink choice defaults to `Unlink only`.
`test_main_cli.py`: `--scan-only` JSON; `--self-test` exit code; unknown flag → exit 2.

## Out of scope
Actual moving/deleting/redownloading (buttons emit signals + open dialogs only; handlers `self._on_move(...)` are stubs that show `"Not implemented yet"` until SP-08/SP-09). Threading (SP-07).

## Risks & notes
- `QApplication` must be a single instance per test process: use the `qapp` fixture from `pytest-qt` (or a session-scoped fixture).
- Headless: never call `QMessageBox.exec()` unconditionally in code paths exercised by `--self-test`; route through an overridable `self._show_error()`.
- `window_geometry`/`window_state` are base64 of `QByteArray` — only this module converts.

## Handoff
Document the CLI flags in `tracking.md` for SP-10's README.
