#!/bin/bash
set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if (( $# == 0 )); then
  python "$package_dir/test_package.py" "$package_dir"
else
  kernel_source=$1
  for test in "$package_dir"/test_*.py; do
    case $test in
      */test_package.py) continue ;;
      */test_gate.py)
        python "$test" --processor-source "$kernel_source/drivers/acpi/processor_idle.c" --pci-source "$kernel_source/drivers/pci/hotplug/pciehp_core.c"
        ;;
      */test_fallback_latency.py)
        python "$test" "$kernel_source/drivers/acpi/processor_idle.c" "$kernel_source/drivers/cpuidle/cpuidle.c" --sanitize
        ;;
      *) python "$test" "$kernel_source" ;;
    esac
  done
fi
