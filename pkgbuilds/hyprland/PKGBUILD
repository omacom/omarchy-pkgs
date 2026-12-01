# Maintainer: Caleb Maclennan <caleb@alerque.com>
# Contributor: ThatOneCalculator <kainoa@t1c.dev>
# Contributor: Brenno Lemos <brenno@syndel.is>
# Contributor: Gabriel Fox <inbox@gabrielfox.dev>

pkgname=(hyprland hyprpm)
pkgver=0.57.2
# Above Arch's 0.57.2-2, so an x86_64 machine that took Arch's build moves to this one
pkgrel=12
pkgdesc='a highly customizable dynamic tiling Wayland compositor'
# Built for x86_64 too, so PCs get the patches below and move with the titlebars plugin: see README.md
arch=(x86_64 aarch64)
url="https://github.com/hyprwm/${pkgname^}"
license=(BSD-3-Clause)
depends=(cairo # libcairo.so
         'aquamarine>=0.16.0-1.2' # IOutput::showsAdoptedPicture, for the startup hold
         libgcc # libgcc_s.so
         'libstdc++' # libstdc++.so
         glibc # libc.so libm.so
         glib2
         glslang # libglslang-default-resource-limits.so libglslang.so
         hyprcursor
         hyprgraphics
         hyprland-guiutils
         hyprlang
         hyprutils
         hyprwire
         lcms2
         libcanberra
         libdrm # libdrm.so
         libei
         libglvnd
         libinput # libinput.so
         libx11
         libxcb # libxcb-dri3.so libxcb-present.so libxcb-render.so libxcb-res.so libxcb-shm.so libxcb.so libxcb-xfixes.so libxcb-xinput.so
         libxcomposite # libxcb-composite.so
         libxcursor # libXcursor.so
         libxfixes
         libxkbcommon
         libxrender
         lua # liblua.so
         mesa # libgbm.so
         muparser # libmuparser.so
         opengl-driver
         pango
         pixman
         re2
         sdbus-cpp
         tomlplusplus
         util-linux-libs
         wayland
         wayland-protocols
         xcb-proto
         xcb-util
         xcb-util-errors # libxcb-errors.so
         xcb-util-image
         xcb-util-keysyms
         xcb-util-renderutil # libxcb-render-util.so
         xcb-util-wm # libxcb-ewmh.so  libxcb-icccm.so
         xorg-xwayland)
makedepends=(cmake
             glaze
             hyprland-protocols
             hyprwayland-scanner
             meson
             ninja
             xorgproto)
optdepends=('hyprpm: build and install plugins'
            'hyprshutdown: clean logout and shutdown helper'
            'xdg-desktop-portal-hyprland: xdg-desktop-portal backend for hyprland')
provides=(wayland-compositor)
_archive="${pkgname^}-$pkgver"
source=("$_archive.tar.gz::$url/releases/download/v$pkgver/source-v$pkgver.tar.gz"
        nvidia-egl-teardown.patch
        wl-output-global-grace.patch
        monitor-rule-vrr.patch
        held-pointer-without-keyboard-focus.patch
        hypr-monitor-added-zoom.patch
        hypr-startup-hold.patch
        hypr-startup-cursor.patch
        modeless-monitor-blur-refresh.patch)
sha256sums=('34dbec0738ab88c8228caf89385662688ab1601ea58fbe5c60a6b6ab383db46d'
            '26d62139b8ae55e286bcdff1838a6bc01a021d8f1039b40b8fa523df83f61610'
            '8fa0f57dc1b3246ab4e30ae81419150f4af7767fb31e739e36c824c6d99fab73'
            'c14fb0ec02d97100bcfa4e5c8daaf524972fa5c665e04960619744ba01c73c39'
            '87b9af2452d79ff23c88864dabab962ac361dda8c8e18a2c3bf5289e19cbe9b0'
            '8dde72284cdddfc7937f1eda9e3fd1c6e1b1392f953ae65ccacee4e3ad43646c'
            'f1fc3883d8e59acb64439a31c08349915373a6ec890584f872a48bcb6a975e9d'
            '753ff50093b7f67e28791d38fdc288d9def18c5db33af3b9a5b0eb5bd768ebd0'
            '7ebff4c4e62f37af181d4bf6397e28b2eeca77ab1cc620af3a466a969f859621')

prepare() {
	ln -sf hyprland-source "$_archive"
	cd "$_archive"
	# Release the EGL context before teardown; NVIDIA's EGL crashes on exit otherwise
	patch -Np1 --fuzz=0 -i "$srcdir/nvidia-egl-teardown.patch"
	# Destroying a wl_output global that clients may still be binding kills every client
	# when a dock's output flaps; wait before destroying it, as wlroots does
	patch -Np1 --fuzz=0 -i "$srcdir/wl-output-global-grace.patch"
	# A reload ignored a monitor rule's vrr unless something else about the rule changed
	patch -Np1 --fuzz=0 -i "$srcdir/monitor-rule-vrr.patch"
	# A pressed surface lost the pointer once it left the surface whenever nothing
	# held keyboard focus, so a drag from a layer over an empty workspace died
	patch -Np1 --fuzz=0 -i "$srcdir/held-pointer-without-keyboard-focus.patch"
	# With the monitorAdded zoom-in disabled, a new monitor still drew 5 frames magnified
	patch -Np1 --fuzz=0 -i "$srcdir/hypr-monitor-added-zoom.patch"
	# With misc:startup_hold_layer, a monitor keeps the picture aquamarine adopted (the boot splash's
	# last frame) until that layer is up and opaque on it
	patch -Np1 --fuzz=0 -i "$srcdir/hypr-startup-hold.patch"
	# With cursor:hide_at_startup, no cursor shows from startup until the client under the pointer
	# sets one or the pointer moves, so none appears over that held picture
	patch -Np1 --fuzz=0 -i "$srcdir/hypr-startup-cursor.patch"
	# A blur refresh aborted on a monitor with no mode yet, such as one reconnecting on wake
	patch -Np1 --fuzz=0 -i "$srcdir/modeless-monitor-blur-refresh.patch"
	sed -i -e '/^release:/{n;s/-D/-DCMAKE_SKIP_RPATH=ON -D/}' Makefile
	sed -i -e '/find_package.glaze/s/7...<8 //' {.,hyprpm,start}/CMakeLists.txt
}

build() {
	cd "$_archive"
	make release PREFIX=/usr
}

package_hyprland() {
	depends+=(libEGL.so
	          libGLESv2.so
	          libaquamarine.so
	          libcanberra.so
	          libeis.so
	          libgio-2.0.so
	          libgobject-2.0.so
	          libhyprcursor.so
	          libhyprgraphics.so
	          libhyprlang.so
	          libhyprutils.so
	          libhyprwire.so
	          liblcms2.so
	          libpango-1.0.so
	          libpangocairo-1.0.so
	          libpixman-1.so
	          libre2.so
	          libreadline.so
	          libsdbus-c++.so
	          libtomlplusplus.so
	          libuuid.so
	          libwayland-server.so
	          libxkbcommon.so)
	cd "$_archive"
	make DESTDIR="$pkgdir" install
	rm -fv "$pkgdir/usr/include/hyprland/src/version.h.in"
	find $pkgdir -name '*hyprpm*' -delete
	install -Dm0644 -t "$pkgdir/usr/share/licenses/$pkgname/" LICENSE
}

package_hyprpm() {
	pkgdesc='Plugin manager for Hyprland'
	depends=(cmake
	         cpio
	         glaze
	         hyprland
	         hyprland-protocols
	         hyprwayland-scanner
	         meson)
	cd "$_archive"
	make DESTDIR="$pkgdir" install
	find $pkgdir -type f,l -not -name '*hyprpm*' -delete
	find $pkgdir -type d -empty -delete
	install -Dm0644 -t "$pkgdir/usr/share/licenses/$pkgname/" LICENSE
}
