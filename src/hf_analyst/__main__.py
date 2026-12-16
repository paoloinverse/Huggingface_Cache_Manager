"""Allow `python -m hf_analyst`."""
from __future__ import annotations

import sys


def _run() -> int:
    try:
        from .main import main
    except ImportError:  # main.py is delivered by SP-06
        sys.stderr.write("hf_analyst.main is not implemented yet (SP-06)\n")
        return 2
    return main()


if __name__ == "__main__":
    raise SystemExit(_run())
