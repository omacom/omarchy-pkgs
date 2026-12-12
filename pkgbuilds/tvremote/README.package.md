# tvremote

A remote control for Android TV devices on the local network: NVIDIA Shield, Chromecast with Google TV, Sony Bravia and the like. It speaks the Android TV Remote protocol v2, the one the Google TV phone app uses, so nothing has to be enabled on the TV. TVs are found over mDNS (with Avahi), paired once with the code the TV shows, and driven from the keyboard in a Qt Quick window that follows the Omarchy theme and language.

Built from the schotek/tvremote release tag. The same binary works without a display (`tvremote key home`, `tvremote launch <link>`), for scripts and Hyprland bindings.

After installing, `tvremote-omarchy` puts a widget with the remote's buttons on the user's Omarchy bar.
