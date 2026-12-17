"""Application entry point (SP-06): ``python -m hf_analyst`` / console script.

Modes
-----
``(default)``       GUI: Fusion style, app name *HF Cache Analyst*, desktop file
                    name ``hf-cache-analyst``, config autoloaded by the window,
                    one asynchronous scan via the SP-07 TaskRunner, then the
                    event loop.
``--scan-only``     headless JSON dump of :meth:`CacheScan.to_json` to stdout and
                    exit — Qt is never imported on this path.  ``--cache ROOT``
                    scans that root; without it the root comes from discovery
                    (config override → env vars → default).
``--self-test``     offscreen smoke test: build the window, wait for the async
                    first scan (SP-07), print a ``models=N`` log line, close
                    after 800 ms, exit 0.

Unknown flags abort with argparse's standard exit code **2**.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import traceback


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
        help="cache root to scan with --scan-only "
             "(default: discover via config override / env / ~/.cache/huggingface/hub)",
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
        return _scan_only(args.cache)

    try:
        return _run_gui(self_test=args.self_test)
    except Exception:
        traceback.print_exc()
        return 1


# --------------------------------------------------------------------------- #
# headless JSON mode — deliberately free of any Qt import
# --------------------------------------------------------------------------- #
def _scan_only(cache_root: str | None) -> int:
    from .config import Config
    from .scanner import scan_cache

    config = Config.load()
    scan = scan_cache(cache_root, config)  # None ⇒ discovery (rule in scan.source)
    print(scan.to_json())
    return 0


# --------------------------------------------------------------------------- #
# GUI mode
# --------------------------------------------------------------------------- #
def _run_gui(*, self_test: bool) -> int:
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
    window = MainWindow(config)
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
        QTimer.singleShot(800, lambda: (window.close(), app.quit()))
        return int(app.exec())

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


def _print_self_test_line(scan) -> None:
    """One greppable line for the acceptance check (`models=4` on the live cache)."""
    counts = {"complete": 0, "partial": 0, "aborted": 0, "unknown": 0}
    models = getattr(scan, "models", None) or []
    for m in models:
        value = getattr(m.state, "value", str(m.state))
        counts[value] = counts.get(value, 0) + 1
    root = getattr(scan, "cache_root", None)
    source = getattr(scan, "source", "") or "?"
    duration = getattr(scan, "duration_s", None)
    dur = f"{duration * 1000:.1f}ms" if isinstance(duration, (int, float)) else "?"
    print(
        f"[self-test] root={root} source={source} models={len(models)} "
        f"complete={counts['complete']} partial={counts['partial']} "
        f"aborted={counts['aborted']} unknown={counts['unknown']} scan_time={dur}"
    )


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
