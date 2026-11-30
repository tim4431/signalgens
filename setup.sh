#!/bin/bash
# Set up this folder on a new machine: the venv, with insthub and this package.
#
#   ./setup.sh             make .venv (Python 3.12) and install requirements.txt into it
#
# Writes only to this folder; no sudo.  insthub comes from ../insthub, editable, when that checkout is
# there (as ~/Code/insthub next to ~/Code/signalgens); else the newest commit of its repository's
# main (run this again to update it).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

command -v uv >/dev/null || { echo "uv is needed (https://docs.astral.sh/uv/)" >&2; exit 1; }
[ -x .venv/bin/python ] || uv venv --python 3.12 .venv
if [ -d ../insthub ]; then
    # One install takes one address per package: the checkout overrides the repository pyproject.toml names.
    uv pip install -p .venv/bin/python -r requirements.txt --override <(echo "-e $(cd ../insthub && pwd)")
else
    uv pip install -p .venv/bin/python -r requirements.txt
fi
echo ">> ready: .venv/bin/insthub serve instruments.toml   (or .venv/bin/python -m pytest tests)"
