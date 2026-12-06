#!/usr/bin/env bash
# Run on a machine WITH internet, same OS/Python as the SEC servers, then copy wheelhouse/ across the air gap.
#   On the air-gapped server:  pip install --no-index --find-links wheelhouse -r requirements.txt
set -euo pipefail
cd "$(dirname "$0")/.."
python -m pip download -r requirements.txt -d wheelhouse
python -m pip wheel . -w wheelhouse --no-deps
echo "Wheelhouse ready: $(ls wheelhouse | wc -l) files"
