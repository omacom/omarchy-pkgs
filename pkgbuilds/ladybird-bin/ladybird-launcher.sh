#!/bin/bash
# Ladybird's bundled Qt only ships the xdgdesktopportal platform theme plugin
# and cannot load system Qt plugins (such as qtengine) built against a newer Qt
# release. Setting QT_QPA_PLATFORMTHEME=xdgdesktopportal lets Ladybird follow
# the desktop color scheme and use the portal file chooser.
export QT_QPA_PLATFORMTHEME=xdgdesktopportal
exec /opt/ladybird/bin/ladybird "$@"
