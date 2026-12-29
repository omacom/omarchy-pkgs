#!/bin/bash
set -euo pipefail

python -m unittest discover -s "${BASH_SOURCE[0]%/*}/tests" -p 'test_*.py'
