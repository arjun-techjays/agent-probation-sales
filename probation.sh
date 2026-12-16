#!/usr/bin/env bash
# Needs uv (https://docs.astral.sh/uv/). The first run installs the packages into .venv in this folder.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
export PYTHONPATH="$HERE"
exec uv run --quiet --project "$HERE" python -m probation.cli "$@"
