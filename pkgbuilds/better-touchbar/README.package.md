# better-touchbar

The Touch Bar on MacBook Pros: Apple Silicon under Asahi, and Intel Macs with a T2 chip. Better Touchbar is a fork of [tiny-dfr](https://github.com/AsahiLinux/tiny-dfr), the Asahi project's Touch Bar daemon, and adds CPU and memory graphs, power draw on the battery button, volume and brightness sliders, and colours. It also ships `tiny-dfr-config`, which changes the configuration safely, and a plugin for the Omarchy bar with the everyday settings and a layout editor.

Built from the schotek/better-touchbar release tag. The program, its systemd service and `/etc/tiny-dfr/config.toml` keep tiny-dfr's names, so the package provides and conflicts with `tiny-dfr`; no Arch or Omarchy repository ships `tiny-dfr` today. udev starts the daemon when a Touch Bar appears, so it does nothing on other machines.

After installing, `better-touchbar-omarchy` puts the settings in the user's bar, and `systemctl --user enable --now tiny-dfr-volume.service` shows the volume level on the slider.
