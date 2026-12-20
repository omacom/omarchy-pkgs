#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python3 -m unittest discover -s "$package_dir/tests" -p 'test_*.py' -v
