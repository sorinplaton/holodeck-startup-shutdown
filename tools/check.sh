#!/bin/sh
# lint + offline tests (no network, no lab): what CI runs, minus ruff
set -e
cd "$(dirname "$0")/.."
python3 -I tools/lint.py
python3 -I -m unittest discover -s tests -t .
