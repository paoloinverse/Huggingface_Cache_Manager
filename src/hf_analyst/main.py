"""Application entry point (SP-06, SP-15): ``python -m hf_analyst`` / console script.

Modes
-----
``(default)``       GUI: Fusion style, app name *HF Cache Analyst*, desktop file
                    name ``hf-cache-analyst``, config autoloaded by the window,
                    one asynchronous multi-tree scan via the SP-07 TaskRunner,
                    then the event loop.
``--scan-only``     headless JSON dump of :meth:`CacheScan.to_json` to stdout and
                    exit — Qt is never imported on this path.  Without ``--cache``
                    it scans **every discovered tree** (``discover_roots`` →
                    ``scan_roots``); ``--cache ROOT`` keeps the legacy single-root
                    scan of that root; ``--root KIND:PATH`` (repeatable) adds
                    run-only user roots and ``--no-auto-roots`` drops auto-detected
                    trees for this run.
``--self-test``     offscreen smoke test: build the window, wait for the async
                    first scan (SP-07), print a ``roots=N … models=N`` log line
                    plus one line per tree, close after 800 ms, exit 0 only when
                    every enabled existing root was scanned without failure.

Unknown flags abort with argparse's standard exit code **2**.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import traceback

#: ``--root KIND:PATH`` kind names (canonical kinds + short aliases).
ROOT_KIND_ALIASES: dict[str, str] = {
    "hf_cache": "hf_cache",
    "hf": "hf_cache",
    "hf_cache_external": "hf_cache_external",
    "hf_external": "hf_cache_external",
    "unsloth": "unsloth",
    "lmstudio": "lmstudio",
    "models_folder": "models_folder",
    "models": "models_folder",
}

ROOT_KIND_HELP = (
    "hf_cache (hf), hf_cache_external (hf_external), unsloth, lmstudio, "
    "models_folder (models)"
)


def parse_root_spec(value: str) -> tuple[str, str]:
    """argparse type for ``--root KIND:PATH`` → ``(kind, path)``.

    Raises :class:`argparse.ArgumentTypeError` (argparse prints usage and exits
    with code 2) when the colon is missing, the kind is unknown or the path is
    empty.  The path is returned verbatim — normalisation happens later with
    :func:`hf_analyst.roots.normalize_root_path`.
    """
    kind_raw, sep, path_raw = value.partition(":")
    if not sep:
        raise argparse.ArgumentTypeError(
            f"expected KIND:PATH, got {value!r} (kinds: {ROOT_KIND_HELP})"
        )
    kind = ROOT_KIND_ALIASES.get(kind_raw.strip().lower())
    if kind is None:
        raise argparse.ArgumentTypeError(
            f"unknown root kind {kind_raw.strip()!r} in {value!r} "
            f"(kinds: {ROOT_KIND_HELP})"
        )
    path = path_raw.strip()
    if not path:
        raise argparse.ArgumentTypeError(
            f"empty path in {value!r} (expected KIND:PATH)"
        )
    return kind, path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hf-cache-analyst",
        description="Inspect, visualize and safely manage Hugging Face Hub caches.",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="print the cache scan as JSON to stdout and exit (no GUI, no Qt)",
    )
    parser.add_argument(
        "--cache",
        metavar="ROOT",
        default=None,
        help="Hugging Face cache root (default: discover all cache trees; with "
             "--scan-only and no --root/--no-auto-roots this keeps the legacy "
             "single-root scan of ROOT)",
    )
    parser.add_argument(
        "--root",
        metavar="KIND:PATH",
        action="append",
        type=parse_root_spec,
        default=[],
        help="add a cache tree for this run only (repeatable, never saved to the "
             f"config; kinds: {ROOT_KIND_HELP})",
    )
    parser.add_argument(
        "--no-auto-roots",
        action="store_true",
        help="do not auto-detect Unsloth / LM Studio trees for this run "
             "(primary HF root, --root and configured user roots are still scanned)",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="headless smoke test: build the window offscreen, scan, close after 800 ms, exit 0",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)  # unknown flag → SystemExit(2)

    if args.scan_only:
        return _scan_only(
            args.cache,
            root_specs=args.root or (),
            no_auto_roots=args.no_auto_roots,
        )

    try:
        return _run_gui(
            self_test=args.self_test,
            cache_root=args.cache,
            root_specs=args.root or (),
            no_auto_roots=args.no_auto_roots,
        )
    except Exception:
        traceback.print_exc()
        return 1


# --------------------------------------------------------------------------- #
# run-only CLI overrides — never written to the config file
# --------------------------------------------------------------------------- #
def _run_config(config, *, cache_root: str | None = None, no_auto_roots: bool = False):
    """Copy of ``config`` with the run-only CLI overrides applied."""
    from .config import Config

    cfg = Config.from_dict(config.to_dict())
    cfg.load_warnings = []
    if no_auto_roots:
        cfg.auto_roots = False
    if cache_root:
        cfg.cache_root_override = str(cache_root)
    return cfg


def _cli_roots(config, *, cache_root: str | None = None, root_specs=(), no_auto_roots: bool = False):
    """Roots for one CLI run: discovery + ``--root`` extras (run-only).

    Returns ``(roots, run_config)``.  ``--cache`` overrides the primary HF root
    path (source ``argument``); ``--no-auto-roots`` sets ``auto_roots=False``;
    ``--root`` specs are appended as ``source="cli"``, ``user_defined=True``
    roots normalised via ``normalize_root_path``.  Nothing is saved to disk.
    """
    from .models import RootKind
    from .roots import add_user_roots, discover_roots

    run_cfg = _run_config(config, cache_root=cache_root, no_auto_roots=no_auto_roots)
    roots = list(discover_roots(run_cfg))
    if cache_root:
        for root in roots:
            if root.kind is RootKind.HF_CACHE:
                root.source = "argument"
                break
    if root_specs:
        add_user_roots(roots, root_specs, source="cli")
    return roots, run_cfg


# --------------------------------------------------------------------------- #
# headless JSON mode — deliberately free of any Qt import
# --------------------------------------------------------------------------- #
def _scan_only(cache_root: str | None, root_specs=(), no_auto_roots: bool = False) -> int:
    from .config import Config
    from .multiscan import scan_roots
    from .scanner import scan_cache

    config = Config.load()
    if cache_root is not None and not root_specs and not no_auto_roots:
        # legacy single-root mode (req. 1): JSON now carries the one root entry
        scan = scan_cache(cache_root, config)
    else:
        roots, run_cfg = _cli_roots(
            config, cache_root=cache_root, root_specs=root_specs,
            no_auto_roots=no_auto_roots,
        )
        scan = scan_roots(roots, config=run_cfg)
    print(scan.to_json())
    return 0


# --------------------------------------------------------------------------- #
# GUI mode
# --------------------------------------------------------------------------- #
def _run_gui(
    *,
    self_test: bool,
    cache_root: str | None = None,
    root_specs=(),
    no_auto_roots: bool = False,
) -> int:
    if self_test:
        # req.: the smoke test must run without a display, whatever the ambient env says
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from .config import Config
    from .ui.main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("HF Cache Analyst")
    set_desktop = getattr(app, "setDesktopFileName", None)
    if callable(set_desktop):  # Qt >= 5.7; guard for exotic builds
        set_desktop("hf-cache-analyst")
    app.setStyle("Fusion")

    config = Config.load()
    run_roots = None
    if cache_root is not None or root_specs or no_auto_roots:
        # run-only overrides: MainWindow scans these roots, the config stays clean
        run_roots, _ = _cli_roots(
            config, cache_root=cache_root, root_specs=root_specs,
            no_auto_roots=no_auto_roots,
        )
    window = MainWindow(config, run_roots=run_roots)
    window.show()
    window.start_scan()  # async via TaskRunner (SP-07); result lands in apply_scan

    if self_test:
        scan = _wait_for_first_scan(window, app)  # pump events until delivered
        if scan is None:
            print(
                "[self-test] FAILED: first scan did not complete in time",
                file=sys.stderr,
            )
            return 1  # no graceful close while a worker may still be stuck
        _print_self_test_line(scan)
        rc = 0
        failed = _failed_roots(scan)
        if failed:
            print(
                "[self-test] FAILED: root(s) did not scan: " + ", ".join(failed),
                file=sys.stderr,
            )
            rc = 1
        QTimer.singleShot(800, lambda: (window.close(), app.quit()))
        app.exec()
        return rc

    return int(app.exec())


def _wait_for_first_scan(window, app, timeout_s: float = 30.0):
    """Pump the event loop until the async first scan (SP-07) has been applied.

    Returns the delivered :class:`~hf_analyst.models.CacheScan`, or ``None``
    when the worker reported failure or the deadline passed — the self-test
    turns that into a non-zero exit instead of a misleading ``models=0`` line.
    """
    state: dict = {"scan": None, "failed": False}

    def _on_finished(scan) -> None:
        state["scan"] = scan

    def _on_failed(message: str) -> None:
        state["failed"] = True
        print(f"[self-test] scan failed: {message}", file=sys.stderr)

    window.runner.scanFinished.connect(_on_finished)
    window.runner.scanFailed.connect(_on_failed)
    deadline = time.monotonic() + timeout_s
    while state["scan"] is None and not state["failed"] and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    return state["scan"]


_STATE_KEYS = ("complete", "partial", "aborted", "unknown")


def _state_counts(models) -> dict[str, int]:
    counts = {key: 0 for key in _STATE_KEYS}
    for m in models or ():
        value = getattr(m.state, "value", str(m.state))
        counts[value] = counts.get(value, 0) + 1
    return counts


def _failed_roots(scan) -> list[str]:
    """Enabled existing roots that could not be scanned (SP-15 req. 3)."""
    prefixes = ("root scan failed", "path is not a directory", "path is not readable")
    failed: list[str] = []
    for root in getattr(scan, "roots", None) or ():
        if not getattr(root, "enabled", True) or not getattr(root, "exists", False):
            continue
        problems = [str(p) for p in (getattr(root, "problems", None) or ())]
        if any(p.startswith(prefixes) for p in problems):
            failed.append(str(getattr(root, "label", "") or getattr(root, "path", "?")))
    return failed


def _print_self_test_line(scan) -> None:
    """Greppable lines: ``roots=N root=… models=N …`` plus one line per tree."""
    models = list(getattr(scan, "models", None) or [])
    counts = _state_counts(models)
    roots = list(getattr(scan, "roots", None) or [])
    root = getattr(scan, "cache_root", None)
    source = getattr(scan, "source", "") or "?"
    duration = getattr(scan, "duration_s", None)
    dur = f"{duration * 1000:.1f}ms" if isinstance(duration, (int, float)) else "?"
    print(
        f"[self-test] roots={len(roots)} root={root} source={source} "
        f"models={len(models)} complete={counts['complete']} "
        f"partial={counts['partial']} aborted={counts['aborted']} "
        f"unknown={counts['unknown']} scan_time={dur}"
    )
    for r in roots:
        rid = getattr(r, "id", "") or ""
        root_models = [m for m in models if (getattr(m, "root_id", "") or "") == rid]
        rc = _state_counts(root_models)
        kind = getattr(getattr(r, "kind", None), "value", str(getattr(r, "kind", "?")))
        layout = getattr(getattr(r, "layout", None), "value", str(getattr(r, "layout", "?")))
        label = getattr(r, "label", "") or kind
        print(
            f"[self-test]   root={label} kind={kind} layout={layout} "
            f"path={getattr(r, 'path', '?')} models={len(root_models)} "
            f"complete={rc['complete']} partial={rc['partial']} "
            f"aborted={rc['aborted']} unknown={rc['unknown']}"
        )


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
