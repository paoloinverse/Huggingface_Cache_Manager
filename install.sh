#!/usr/bin/env bash
# HF Cache Analyst — one-command installer for Ubuntu 24.04 / 26.04 LTS.
#
#   ./install.sh              install into ./.venv + add the app-grid launcher
#   ./install.sh --dry-run    print every action without changing anything
#   ./install.sh --uninstall  remove the launcher and ./.venv (keeps your settings)
#
# No sudo anywhere: everything lands in this folder (.venv/) and in
# ~/.local/share/applications/.  Re-running is safe (idempotent).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV_DIR="$SCRIPT_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
APP_BIN="$VENV_DIR/bin/hf-cache-analyst"
DESKTOP_TEMPLATE="$SCRIPT_DIR/hf-cache-analyst.desktop"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_FILE="$DESKTOP_DIR/hf-cache-analyst.desktop"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/hf-cache-analyst"
MIN_PY="3.12"
APT_LINE="sudo apt update && sudo apt install -y python3 python3-venv python3-pip libxcb-cursor0 libegl1 libxkbcommon0"

DRY_RUN=0
UNINSTALL=0

usage() {
    cat <<EOF
Usage: ./install.sh [--dry-run] [--uninstall] [--help]

  (no option)   create .venv, install dependencies, add the app-grid launcher
  --dry-run     print the steps without executing them
  --uninstall   remove the .desktop launcher and .venv; keeps $CONFIG_DIR
  --help        show this text
EOF
}

for arg in "$@"; do
    case "$arg" in
        --dry-run)   DRY_RUN=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help)   usage; exit 0 ;;
        *)
            echo "install.sh: unknown option '$arg'" >&2
            usage >&2
            exit 2
            ;;
    esac
done

run() {
    # Echo the command, then run it — or only echo it under --dry-run.
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] %s\n' "$*"
    else
        printf '+ %s\n' "$*"
        "$@"
    fi
}

# --------------------------------------------------------------------------- #
# --uninstall: remove the launcher + .venv, keep the config
# --------------------------------------------------------------------------- #
if [ "$UNINSTALL" -eq 1 ]; then
    echo "Uninstalling HF Cache Analyst (your settings in $CONFIG_DIR are kept)..."
    if [ -e "$DESKTOP_FILE" ] || [ -L "$DESKTOP_FILE" ]; then
        run rm -f -- "${DESKTOP_FILE:?}"
    else
        echo "  launcher already absent: $DESKTOP_FILE"
    fi
    if [ -d "$VENV_DIR" ]; then
        run rm -rf -- "${VENV_DIR:?}"
    else
        echo "  virtual environment already absent: $VENV_DIR"
    fi
    if command -v update-desktop-database >/dev/null 2>&1; then
        run update-desktop-database "$DESKTOP_DIR"
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "Dry run complete — nothing was removed."
    else
        echo "Done. Settings kept in: $CONFIG_DIR"
    fi
    exit 0
fi

# --------------------------------------------------------------------------- #
# prerequisites: python3 >= 3.12 with the venv module
# --------------------------------------------------------------------------- #
if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 was not found on this system." >&2
    echo "Install the prerequisites first:" >&2
    echo "  $APT_LINE" >&2
    exit 1
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
    echo "ERROR: Python $MIN_PY or newer is required, found: $(python3 --version 2>&1)" >&2
    echo "Install the prerequisites first:" >&2
    echo "  $APT_LINE" >&2
    exit 1
fi

if [ ! -f "$DESKTOP_TEMPLATE" ]; then
    echo "ERROR: launcher template missing: $DESKTOP_TEMPLATE" >&2
    exit 1
fi

# --------------------------------------------------------------------------- #
# virtual environment (created once, re-used on re-runs)
# --------------------------------------------------------------------------- #
if [ -x "$VENV_PY" ]; then
    echo "Virtual environment already present: $VENV_DIR"
else
    echo "Creating virtual environment in $VENV_DIR ..."
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] python3 -m venv %s\n' "$VENV_DIR"
    else
        if ! python3 -m venv "$VENV_DIR"; then
            echo "ERROR: 'python3 -m venv' failed — the venv module is probably missing." >&2
            echo "Install the prerequisites first:" >&2
            echo "  $APT_LINE" >&2
            exit 1
        fi
    fi
fi

# --------------------------------------------------------------------------- #
# dependencies
# --------------------------------------------------------------------------- #
run "$VENV_PY" -m pip install --upgrade pip
run "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt"
run "$VENV_PY" -m pip install -e "$SCRIPT_DIR"

# --------------------------------------------------------------------------- #
# app-grid launcher (~/.local/share/applications/hf-cache-analyst.desktop)
# --------------------------------------------------------------------------- #
if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] write %s (Exec=%s)\n' "$DESKTOP_FILE" "$APP_BIN"
    printf '[dry-run] chmod +x %s\n' "$DESKTOP_FILE"
    if command -v update-desktop-database >/dev/null 2>&1; then
        printf '[dry-run] update-desktop-database %s\n' "$DESKTOP_DIR"
    fi
else
    mkdir -p "$DESKTOP_DIR"
    sed "s|@EXEC@|$APP_BIN|g" "$DESKTOP_TEMPLATE" > "$DESKTOP_FILE.tmp"
    mv -f -- "$DESKTOP_FILE.tmp" "$DESKTOP_FILE"
    chmod +x "$DESKTOP_FILE"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$DESKTOP_DIR" || true
    fi
fi

echo
if [ "$DRY_RUN" -eq 1 ]; then
    echo "Dry run complete — nothing was changed."
else
    echo "Installed. Launch 'HF Cache Analyst' from your app grid,"
    echo "or run: $APP_BIN"
fi
