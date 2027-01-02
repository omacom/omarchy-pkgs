#!/bin/bash
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/PKGBUILD"

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
cd "$scratch"

# Each GPU plugin links the private ggml library in the base package.
# Stage a stand-in so we can check the split without compiling Ollama.
for backend in vulkan cuda; do
  (
    pkgname=ollama-$backend
    pkgdir=$scratch/$pkgname
    mkdir -p "ollama/staging-install/usr/lib/ollama/$backend"
    "package_$pkgname"
    if [[ " ${depends[*]} " != *" ollama=$pkgver-$pkgrel "* ]]; then
      echo "$pkgname must depend on ollama=$pkgver-$pkgrel" >&2
      exit 1
    fi
  )
done
