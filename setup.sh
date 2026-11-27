#!/bin/bash
# Set up this folder on a new machine: the venv, with insthub from ../insthub and this package.
#
#   ./setup.sh             make .venv (Python 3.12) and install requirements.txt into it
#
# Writes only to this folder; no sudo.  requirements.txt installs insthub from ../insthub, so the
# two folders must sit next to each other (as ~/Code/insthub and ~/Code/signalgens).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

command -v uv >/dev/null || { echo "uv is needed (https://docs.astral.sh/uv/)" >&2; exit 1; }
[ -d ../insthub ] || { echo "../insthub is missing: clone https://github.com/tim4431/insthub next to this folder" >&2; exit 1; }
[ -x .venv/bin/python ] || uv venv --python 3.12 .venv
uv pip install -p .venv/bin/python -r requirements.txt
echo ">> ready: .venv/bin/insthub serve instruments.toml   (or .venv/bin/python -m pytest tests)"
