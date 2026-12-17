"""Minimal cache-scan JSON dump — SP-04 req. 14.

``python -m hf_analyst.scan [CACHE_ROOT] [--json]`` prints the full
:class:`~hf_analyst.models.CacheScan` of a Hugging Face cache as JSON.  With no
argument the root is discovered through :func:`~hf_analyst.scanner.discover_cache_root`
(config override → env vars → default).  The real CLI (options, UI handoff)
arrives in SP-06 / SP-10 — this module stays a thin stdlib-only wrapper.
"""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    from .scanner import scan_cache  # local import keeps --help instant & headless-safe

    parser = argparse.ArgumentParser(
        prog="python -m hf_analyst.scan",
        description="Scan a Hugging Face cache root and print the CacheScan as JSON.",
    )
    parser.add_argument(
        "cache_root",
        nargs="?",
        default=None,
        help="cache root to scan (default: discover via config/env priority order)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit JSON (the only format for now; accepted for forward compatibility)",
    )
    args = parser.parse_args(argv)

    try:
        scan = scan_cache(args.cache_root)
    except Exception as exc:  # pragma: no cover - scan_cache never raises on IO
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(scan.to_json())
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
