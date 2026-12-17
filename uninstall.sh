#!/usr/bin/env bash
# Remove the HF Cache Analyst app-grid launcher and the local virtual environment.
# Your settings in ~/.config/hf-cache-analyst/ are kept.
#
# This is a thin wrapper around: ./install.sh --uninstall
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/install.sh" --uninstall "$@"
