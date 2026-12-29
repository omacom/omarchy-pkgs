#!/bin/bash
set -euo pipefail
cd "${BASH_SOURCE[0]%/*}"
python3 -m unittest discover -s tests -p 'test_resume.py' -v
