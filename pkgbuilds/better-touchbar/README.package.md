# better-touchbar

An optional, drop-in alternative to `tiny-dfr` for the 13-inch MacBook Pros with a Touch Bar (`apple,j293` M1 and `apple,j493` M2). Better Touchbar is a fork of [tiny-dfr](https://github.com/AsahiLinux/tiny-dfr) 0.3.9, the Asahi project's Touch Bar daemon. It adds volume and brightness sliders, CPU and memory graphs, power draw on the battery button, and colours. It also ships `tiny-dfr-config`, which checks a configuration before saving it, and a plugin for the Omarchy bar with the everyday settings and a layout editor.

Built from the schotek/better-touchbar release tag. The program, its systemd service and `/etc/tiny-dfr/config.toml` keep tiny-dfr's names, so an existing configuration keeps working. The package provides and conflicts with `tiny-dfr`, so it also satisfies `omarchy-mac`'s dependency on it. Nothing replaces `tiny-dfr` automatically.

To switch, run `sudo pacman -S better-touchbar` in a terminal and confirm the removal of `tiny-dfr`. A `--noconfirm` install, such as the one from the Omarchy menu, stops at the conflict. The running daemon is restarted. To switch back, run `sudo pacman -S tiny-dfr` and then `sudo systemctl restart tiny-dfr.service`.

After installing, `better-touchbar-omarchy` puts the settings in the user's bar, and `systemctl --user enable --now tiny-dfr-volume.service` shows the volume level on the slider. The sliders and graphs appear once they are added to the layout; until then the Touch Bar looks as it does with `tiny-dfr`.
