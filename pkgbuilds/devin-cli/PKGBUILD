# Maintainer: The Omarchy Authors
pkgname=devin-cli
pkgver=3000.18.13
pkgrel=1
pkgdesc="Devin for Terminal, Cognition's coding agent CLI"
arch=('x86_64' 'aarch64')
url="https://docs.devin.ai/cli"
license=('LicenseRef-Cognition')
# The binary is statically linked, so it depends on nothing.
optdepends=('git: work with repositories')
options=('!strip' '!debug')
# Copied from https://cognition.ai/terms-of-service, the license the devin npm package names.
source=('Cognition-Platform-Terms')
source_x86_64=("devin-${pkgver}-x86_64.tar.gz::https://static.devin.ai/cli/${pkgver}/devin-${pkgver}-x86_64-unknown-linux.tar.gz")
source_aarch64=("devin-${pkgver}-aarch64.tar.gz::https://static.devin.ai/cli/${pkgver}/devin-${pkgver}-aarch64-unknown-linux.tar.gz")
noextract=("devin-${pkgver}-x86_64.tar.gz" "devin-${pkgver}-aarch64.tar.gz")
sha256sums=('de69acad53d40805405affe8bcdd80c0c2c8fe60a2389ac2ebb6b402fb9e1a4b')
sha256sums_x86_64=('1edcb419fd3b1327624c2458d7d08db653a7619a6b57831076a7fe6c89f3589d')
sha256sums_aarch64=('b21fd1d1fb0f00bdc05adb81cd9e0ef535e96ae35ca8a3f7ade008b7391b400f')

package() {
  # Devin reads its bundled docs from share/devin beside bin/.
  install -dm755 "${pkgdir}/usr/lib/${pkgname}" "${pkgdir}/usr/bin" "${pkgdir}/usr/share"
  bsdtar --no-same-owner -xf "${srcdir}/devin-${pkgver}-${CARCH}.tar.gz" -C "${pkgdir}/usr/lib/${pkgname}"
  mv "${pkgdir}/usr/lib/${pkgname}/share/man" "${pkgdir}/usr/share/man"

  # Devin only updates itself from the per-user layout its install script
  # creates (~/.local/share/devin). Installed here, that updater stays off and
  # pacman brings new releases. It has no switch to hide its notice of a newer
  # release.
  ln -s "/usr/lib/${pkgname}/bin/devin" "${pkgdir}/usr/bin/devin"

  install -Dm644 Cognition-Platform-Terms "${pkgdir}/usr/share/licenses/${pkgname}/LICENSE"
}
