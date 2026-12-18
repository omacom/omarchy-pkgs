-- To opt in, add this line to the end of ~/.config/hypr/hyprland.lua
-- dofile("/usr/share/chatgpt/chatgpt-controls.lua")
-- Remove the line before uninstalling ChatGPT.

-- Keep ChatGPT's own title-bar buttons hidden while Hyprland manages the window.
o.window({ class = "^chatgpt$", initial_title = "^ChatGPT$" }, {
  suppress_event = "fullscreen maximize",
  fullscreen_state = "0 2",
  sync_fullscreen = false,
})
