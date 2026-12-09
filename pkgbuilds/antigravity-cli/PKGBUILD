# Maintainer: The Omarchy Authors
pkgname=antigravity-cli
pkgver=1.5.27
pkgrel=1
pkgdesc="Google Antigravity CLI (agy), a terminal coding agent"
arch=('x86_64' 'aarch64')
url="https://github.com/google-antigravity/antigravity-cli"
license=('LicenseRef-Google-Antigravity')
depends=('glibc')
options=('!strip' '!debug')
_dl="https://github.com/google-antigravity/antigravity-cli/releases/download/${pkgver}"
# TERMS is https://antigravity.google/terms, which the README names as the CLI's terms.
source=('TERMS')
source_x86_64=("agy-${pkgver}-x86_64.tar.gz::${_dl}/agy_cli_linux_x64.tar.gz")
source_aarch64=("agy-${pkgver}-aarch64.tar.gz::${_dl}/agy_cli_linux_arm64.tar.gz")
noextract=("agy-${pkgver}-x86_64.tar.gz" "agy-${pkgver}-aarch64.tar.gz")
sha256sums=('e13239673ed0adf44fe2eeab19e3e33ebca2d8fa4851ee548f018c3d47f646f1')
sha256sums_x86_64=('7265b9b1ce68fce4e5b29e12bcfbb2c67a04c675d5b1f7698ed6d693e93422d2')
sha256sums_aarch64=('bd48b7c4d813475221540ed0dc6e1b7bdc5403f7a7542dab0a7f420bd44ae54d')

package() {
  # The archive holds one binary, named antigravity. Install it as agy only:
  # /usr/bin/antigravity belongs to the antigravity desktop app.
  install -d "${pkgdir}/usr/bin"
  bsdtar --no-same-owner -xOf "${srcdir}/agy-${pkgver}-${CARCH}.tar.gz" antigravity >"${pkgdir}/usr/bin/agy"
  chmod 755 "${pkgdir}/usr/bin/agy"

  # agy has no switch for its background self-update. It skips the update when
  # the directory holding the binary is not writable, as /usr/bin is not, so
  # pacman stays the only thing that replaces it.

  install -Dm644 "${srcdir}/TERMS" "${pkgdir}/usr/share/licenses/${pkgname}/LICENSE"
}
