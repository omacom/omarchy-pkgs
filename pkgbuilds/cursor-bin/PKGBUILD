# Maintainer: Gunther Schulz <dev@guntherschulz.de>

pkgname=cursor-bin
pkgver=3.37.9
pkgrel=2
pkgdesc='Grok Build, the AI code editor formerly called Cursor'
arch=('x86_64' 'aarch64')
url="https://grok.com/product/build"
license=('LicenseRef-Cursor_EULA')
# upstream uses Electron newer than internal VSCode
_electron=electron42
depends=(xdg-utils gcc-libs hicolor-icon-theme libxkbfile)
depends_x86_64=(ripgrep $_electron nodejs)
# ARM retains bundled Electron because electron42 is unavailable in ALARM.
depends_aarch64=(
  alsa-lib at-spi2-core ca-certificates cairo curl dbus expat glib2 glibc gtk3
  libcups libsecret libx11 libxcb libxcomposite libxdamage libxext libxfixes
  libxkbcommon libxrandr mesa nspr nss pango systemd-libs which
)
options=(!strip !debug) # Don't break ext of VSCode
_commit=7dd8d6c50e5b31703f6680c0f888041fe403ee92
source_x86_64=("https://downloads.cursor.com/production/${_commit}/linux/x64/deb/amd64/deb/cursor_${pkgver}_amd64.deb"
"https://gitlab.archlinux.org/archlinux/packaging/packages/code/-/raw/main/code."{sh,mjs}
rg.sh)
sha512sums_x86_64=('44d73e7ef40d00ccb939ff97a2011bd56a2e63188a691fc1caa6599bcf72e4508ad9607c3564ee221e538f6a69163b2adcb81be9b3ce3ff26d2921a497da1ac0' '937299c6cb6be2f8d25f7dbc95cf77423875c5f8353b8bd6cd7cc8e5603cbf8405b14dbf8bd615db2e3b36ed680fc8e1909410815f7f8587b7267a699e00ab37' '793f9ff6306e3992ac89802d98110cba288ea1181a901467333293b7d76182ef9792c2a39ff49d9347a18a174b1f42bc58862091dff583f4146c2704eea28033' 'e79fe7659f59d1ae02fc68816399bfd31587315df6cdb6ccf1d0ca76f7cdc692c2a42b30591c0091147bd97ef14b1c7745dc26bd7cb3ea6bba45698e5044fa2a')
source_aarch64=("https://downloads.cursor.com/production/${_commit}/linux/arm64/deb/arm64/deb/cursor_${pkgver}_arm64.deb"
cursor.sh)
sha512sums_aarch64=('38921e9979cfff431d8de980875531f587320e66147262b00cd0b41e3339840ad4dcba248e9e8a01f75407218ff2a8d5e9ab751716e6d9b1ff159a9956453d45' '612bc73b650ca9cd0e7bc604d485b2a5416d7260f05b8d86c0594dff37d8a90a1f4e7bbc7deffbe4320d834d0611cf77c17c064d01bc8e54205f9f08f30ae35d')
noextract=(cursor_${pkgver}_amd64.deb cursor_${pkgver}_arm64.deb) # avoid double tarball
_app=usr/share/cursor/resources/app
package() {
  local deb="cursor_${pkgver}_amd64.deb"
  local -a excludes=(--exclude 'usr/share/cursor/[^r]*' --exclude 'usr/share/cursor/*.pak')
  if [[ "$CARCH" == aarch64 ]]; then
    deb="cursor_${pkgver}_arm64.deb"
    # Keep bundled Electron; omit Debian's AppArmor and sysctl settings.
    excludes=(--exclude './etc')
  fi
  bsdtar -xOf "${srcdir}/${deb}" data.tar.xz | tar -xJf - -C "$pkgdir" "${excludes[@]}"
  cd "$pkgdir"
  # Disable Cursor's bundled updater; Omarchy manages updates via pacman (#238).
  sed -i '/^[[:space:]]*"\(backupUpdateUrl\|updateUrl\)":/d' \
    "${_app}/product.json"
  mv usr/share/zsh/{vendor-completions,site-functions}
  sed -i -E 's|^Exec=/usr/share/cursor/[^ ]+|Exec=/usr/bin/cursor|' usr/share/applications/cursor*.desktop
  if [[ "$CARCH" == aarch64 ]]; then
    install -Dm755 "${srcdir}/cursor.sh" usr/bin/cursor
    ln -sf cursor usr/bin/grok-build
    # Use Electron's unprivileged namespace sandbox.
    chmod 0755 usr/share/cursor/chrome-sandbox
    return
  fi
  ln -sf /usr/bin/node ${_app}/resources/helpers/node
  install -Dm755 "${srcdir}/rg.sh" ${_app}/node_modules/@vscode/ripgrep/bin/rg
  ln -sf /usr/bin/xdg-open ${_app}/node_modules/open/xdg-open
  sed -e "1s|.*|#!/usr/lib/${_electron}/electron|" \
      -e "s|code-oss|cursor|g" -e "s|code.mjs|cursor.mjs|g" \
    "${srcdir}"/code.mjs | install -Dm644 /dev/stdin "${pkgdir}/${_app}/cursor.mjs"
  sed -e "s|code-flags|cursor-flags|" -e "s|/usr/lib/code|/${_app}|" -e "s|/usr/lib/code/code.mjs|/${_app}/cursor.mjs|" \
    -e "s|name=electron|name=${_electron}|" "${srcdir}"/code.sh | install -Dm755 /dev/stdin "${pkgdir}"/usr/share/cursor/cursor
  install -d "$pkgdir"/usr/bin
  ln -sf /usr/share/cursor/cursor "$pkgdir"/usr/bin/cursor
  # The deb's launchers point at the bundled Grok Build binary the excludes drop.
  ln -sf /usr/share/cursor/cursor "$pkgdir"/usr/bin/grok-build
}
