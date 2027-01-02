#!/usr/bin/env bash
set -euo pipefail

pkg_dir="$(cd "$(dirname "$0")" && pwd)"
bash -n "$pkg_dir/PKGBUILD"

(
  # shellcheck disable=SC1091
  source "$pkg_dir/PKGBUILD"
  [[ "$pkgname" == "vmaf" ]]
  [[ "${arch[*]}" == "aarch64" ]]
  printf '%s\n' "${makedepends[@]}" | grep -Fxq 'xxd'
  printf '%s\n' "${makedepends[@]}" | grep -Fxq 'meson'
  grep -Fq -- "-Dbuilt_in_models='true'" "$pkg_dir/PKGBUILD"
  grep -Fq 'check-default-model' "$pkg_dir/PKGBUILD"
)

# Verify check-default-model.c compiles cleanly against a minimal libvmaf header stub.
scratch="$(mktemp -d "${TMPDIR:-/var/tmp}/vmaf-test.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT
mkdir -p "$scratch/libvmaf"
cat >"$scratch/libvmaf/model.h" <<'__HDR__'
#include <stdint.h>
typedef struct VmafModel VmafModel;
enum VmafModelFlags { VMAF_MODEL_FLAGS_DEFAULT = 0 };
typedef struct VmafModelConfig { const char *name; uint64_t flags; } VmafModelConfig;
int vmaf_model_load(VmafModel **model, VmafModelConfig *cfg, const char *version);
void vmaf_model_destroy(VmafModel *model);
__HDR__
cat >"$scratch/stub.c" <<'__STUB__'
#include <string.h>
#include <libvmaf/model.h>
static int dummy_model;
int vmaf_model_load(VmafModel **model, VmafModelConfig *cfg, const char *version) {
  (void)cfg;
  if (version && strcmp(version, "vmaf_v0.6.1") == 0) {
    *model = (VmafModel *)&dummy_model;
    return 0;
  }
  return -22;
}
void vmaf_model_destroy(VmafModel *model) { (void)model; }
__STUB__
gcc -O2 -Wall -Wextra -Werror -I"$scratch" "$pkg_dir/check-default-model.c" "$scratch/stub.c" -o "$scratch/check-default-model"
"$scratch/check-default-model"
echo "PASS: vmaf PKGBUILD metadata and check-default-model.c"
