-- Gaze is a status panel that sits over the desktop. It must not pull the
-- keyboard away from whatever is being worked in, so it does not take focus
-- when it opens.
--
-- Add this to ~/.config/hypr/hyprland.lua and run: hyprctl reload
o.window("gaze", { no_focus = true })
