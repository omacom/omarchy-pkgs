# foot

Arch's `extra/foot`, built for `x86_64` and `aarch64` with four patches that make URLs clickable: hovering a URL underlines it and shows a hand pointer, and a plain click opens it with `[url] launch` (`xdg-open` by default). `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so this build replaces Arch's and Arch Linux ARM's foot.

foot is Omarchy's default terminal, but upstream has declined clickable URLs ("not now, and not in the future": `dnkl/foot#2162`, `#2189`) in favour of its keyboard URL mode (`Ctrl+Shift+O`). That mode still works as before.

## The patches

All four reuse foot's URL mode code: the same detection (`[url] regex` and OSC-8 hyperlinks, through `urls_collect()`) and the same launcher (`activate_url()`, with an XDG activation token).

1. `0001-open-url-mouse-action.patch`: a new `[mouse-bindings]` action, `open-url`, that opens the URL under the pointer. Unbound by default; when the pointer is not on a URL, the click is not consumed.
2. `0002-click-to-open-option.patch`: `[url] click-to-open` (boolean). A plain left click, pressed and released on the same cell without moving to another cell in between and without modifiers other than the selection override ones, opens the URL there and drops the one-cell selection. The URL opens once foot's multi-click window (300 ms) passes without a second press, so a double or triple click on a URL still selects the word or line instead of opening it. Dragging still selects text, including a URL's; double and triple clicks still select words and lines; and clicks still go to applications that grab the mouse (vim, htop).
3. `0003-hover-underline.patch`: with `click-to-open` on, the URL under the pointer is underlined (with `[url] style` and the `urls` color) and the pointer becomes `pointer`/`hand2`. The underline is drawn at render time from the URL's range, not by setting cell attributes, so it cannot stick to text that changes; it is dropped when the pointer leaves the window and when new output arrives. The screen is scanned for URLs only when the pointer moves to another cell, and the underline is also dropped when the view scrolls or jumps.
4. `0004-click-to-open-default-on.patch`: Omarchy's default, `click-to-open=yes`. `click-to-open=no` in `foot.ini` turns it off.

`0001`-`0003` are written to apply upstream on their own (off by default, documented in `foot.ini(5)`); `0004` is Omarchy's choice.

## Evidence

- MacBook Pro 16" M3 Pro (J516s, `aarch64`, `linux-aurora 7.3.0`), Omarchy 4.6.3: the patches build with zero warnings on foot 1.28.0 and 1.29.0, `ninja -C build test` passes, and `foot --check-config` accepts `click-to-open` and `open-url`. Used day to day on 1.28.0 as `foot --server` with `footclient`: a click on a URL opens it in the default browser. This recipe builds with `makepkg` on `aarch64` (PGO `full-headless-sway`, tests pass) and the resulting `foot 1.29.0-3` is installed there.

## Updates

Updates are reviewed (`"review": true`): a new foot release opens a draft PR. Before marking one ready:

- The patches apply with `--fuzz=0`, so changed surrounding code fails loudly in `prepare()`; rebase them on the new tag.
- Compare Arch's [PKGBUILD](https://gitlab.archlinux.org/archlinux/packaging/packages/foot) for new dependencies or build options.
- Keep `pkgrel` above Arch's for the same `pkgver`, so this build replaces it.

## Retiring the carry

Drop this recipe if upstream foot gains clickable URLs. Deleting the directory is not enough: the published package keeps shadowing Arch's until a maintainer unpublishes it from each channel (see *Retire a package* in the repository README).
