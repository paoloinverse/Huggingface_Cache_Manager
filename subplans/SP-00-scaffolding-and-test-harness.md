# SP-00 — Project Scaffolding & Test Harness

| Field | Value |
|---|---|
| **Wave** | 1 (Foundation) |
| **Milestones** | prerequisite for all |
| **Depends on** | — |
| **Blocks** | SP-01 … SP-10 |
| **Status** | ☐ Not started |

## Goal
Create the repository skeleton, pin the two third-party dependencies, create the project venv, and build a pytest harness that (a) runs headless Qt tests, and (b) ships a **synthetic cache fixture factory** that every later subplan reuses. No product logic here.

## Read first
`subplans/00-index.md` (conventions, contracts, layout facts), master plan §2, §3, §7.

## Deliverables

| Path | Content |
|---|---|
| `requirements.txt` | `PySide6-Essentials>=6.8,<7` and `huggingface_hub>=1.0,<2` (runtime); dev extra `pytest>=8`, `pytest-qt>=4.4` in `requirements-dev.txt` |
| `pyproject.toml` | project metadata, `src` layout, `[project.scripts] hf-cache-analyst = "hf_analyst.main:main"`, `[tool.pytest.ini_options] pythonpath=["src"]`, `testpaths=["tests"]`, markers `gui`, `slow`, `realcache` |
| `src/hf_analyst/__init__.py` | `__version__ = "0.1.0"` |
| `src/hf_analyst/ui/__init__.py` | empty package marker |
| `src/hf_analyst/__main__.py` | `from .main import main; main()` (main.py arrives in SP-06; leave a stub that raises SystemExit("not implemented yet") only if needed — prefer a guarded import) |
| `tests/__init__.py`, `tests/conftest.py` | fixture factory (below) + shared helpers |
| `tests/test_scaffold.py` | imports, version, `python -m hf_analyst --help` returns 0 once main exists (skip while absent) |
| `.gitignore` | `.venv/`, `__pycache__/`, `*.pyc`, `.pytest_cache/`, `*.egg-info/` |
| `.venv/` | created, **not** committed; `PySide6-Essentials`, `huggingface_hub`, `pytest`, `pytest-qt` installed |

## Requirements

1. **Venv.** Create `.venv` with the first working interpreter among `/usr/bin/python3.12`, `/usr/bin/python3.13`, `python3` (this box: studio python 3.13.12 works, `/usr/bin/python3.12` exists). Install requirements. Record the chosen interpreter + versions in `tracking.md`.
2. **No Qt at import time for core modules.** `tests/conftest.py` sets `os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")` before any Qt import.
3. **Fixture factory** in `tests/conftest.py` (pure functions + pytest fixtures, all under `tmp_path`):

   | Fixture | Builds |
   |---|---|
   | `classic_cache` | 1 org, 2 models; real blobs in `models--*/blobs/<40-hex sha1>`; `snapshots/<40-hex commit>/<file>` relative symlinks `../../blobs/<sha1>` (1-hop); `refs/main`; `config.json` with `torch_dtype`; one `.safetensors` + one `.json` |
   | `shared_blob_cache` | mirror of the live layout: `hub/blobs/<xx>/<sha256>` master files, `hub/blobs/.huggingface-shared-blobs` = `1`, per-model `blobs/<sha>` symlinks `../../blobs/<xx>/<sha>`, snapshot links `../../blobs/<sha>` (→ 2-hop cascade), `.refs` sidecars listing referrers, `.locks/<models--…>/…lock`, `trees/<commit>.json`, `.transport.companion`; **one blob shared by two models** |
   | `gguf_cache` | GGUF repo with `Q8_0/…-00001-of-00002.gguf`, `Q8_0/…-00002-of-00002.gguf`, `mmproj-BF16.gguf`, `MTP/dflash-…-Q8_0.gguf` (nested dirs → `../../../blobs/…` links) |
   | `partial_cache` | model with `blobs/<sha>.incomplete` file + active lock |
   | `broken_cache` | snapshot symlink to a missing blob; dangling model blob symlink |
   | `loop_cache` | `a -> b`, `b -> a` symlink loop inside a snapshot |
   | `external_model_cache` | `models--org--name` is a **symlink** to a dir outside the cache root (simulates a previous Move & Symlink) |
   | `real_cache` | returns `Path(<workspace>/.cache/huggingface/hub)`; `pytest.skip` if absent; **read-only use only** |

   Helper functions: `make_blob(dir, data: bytes) -> Path`, `sha256_of(data) -> str`, `sha1_of(data) -> str`, `make_link(target, link_path) -> Path`, `build_model(root, org, name, files: dict[str, bytes], *, layout="classic"|"shared", shared_with: str|None) -> Path`.
   Fixtures must be **tiny** (bytes, not MBs) and fast (<50 ms each).
4. **`tests/test_scaffold.py`** verifies: package imports without Qt; `PySide6.QtWidgets.QApplication` can be constructed offscreen and `QWidget()` can be created; `huggingface_hub` imports and reports a version; every fixture builds and its expected symlink topology exists (e.g. `shared_blob_cache` snapshot entry resolves in 2 hops).
5. **pytest markers**: `gui` (needs QApplication), `slow` (>1 s), `realcache` (touches the live cache read-only). Default run excludes nothing (they're all fast) — document `pytest -m "not realcache"`.
6. Do **not** write product code here. `scanner.py`, `models.py`, etc. are created by their owning subplans.

## Acceptance criteria
- [ ] `.venv/bin/python -c "import PySide6.QtWidgets, huggingface_hub; print('ok')"` prints `ok`
- [ ] `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q` passes (all fixtures build)
- [ ] `grep -rn "PySide6" src/hf_analyst/` returns nothing outside `ui/` and `main.py`
- [ ] `git status` clean of `.venv/`, `__pycache__` (via `.gitignore`)

## Test plan
`tests/test_scaffold.py::test_core_imports_headless`, `::test_qt_offscreen_widget`, `::test_hf_hub_version`, `::test_fixture_topology_classic`, `::test_fixture_topology_shared_cascade`, `::test_fixture_loop_and_broken`.

## Out of scope
Any scanning, config, UI, operations code. `install.sh` (SP-10).

## Risks & notes
- `PySide6` full meta-package pulls Addons (~200 MB extra). We pin **`PySide6-Essentials`** which provides `PySide6.QtCore/QtGui/QtWidgets/QtTest` — everything this app uses. Log as ADL.
- Live environment has no `DISPLAY`; never rely on a real window server.
- The shell tool blocks `rm`; test teardown uses pytest's `tmp_path` cleanup (Python-level).

## Handoff (append to `tracking.md`)
Versions installed, interpreter chosen, fixture list, and `STATE:` line.
