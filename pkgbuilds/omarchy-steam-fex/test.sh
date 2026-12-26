#!/bin/bash
set -euo pipefail
python3 "$(dirname "$0")/test-launcher.py"
python3 "$(dirname "$0")/test-launch-shell.py"
