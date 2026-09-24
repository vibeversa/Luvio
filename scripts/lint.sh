#!/usr/bin/env bash
set -euo pipefail

echo "Running ruff check --select F app/ ..."
ruff check --select F app/

echo "Running pytest -m 'not integration' ..."
pytest -m "not integration"
