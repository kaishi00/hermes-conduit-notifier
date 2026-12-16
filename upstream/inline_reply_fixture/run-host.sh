#!/usr/bin/env bash
# Run from a developer environment with already-installed Hermes dependencies.
set -euo pipefail
here=$(cd -- "$(dirname -- "$0")" && pwd)
export HERMES_DISABLE_LAZY_INSTALLS=1
exec "${HERMES_TEST_PYTHON:-python3}" "$here/run.py" "$@"
