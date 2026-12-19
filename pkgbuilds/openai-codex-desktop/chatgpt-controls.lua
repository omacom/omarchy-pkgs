-- To opt in, add this line to the end of ~/.config/hypr/hyprland.lua
-- dofile("/usr/share/chatgpt/chatgpt-controls.lua")
-- Remove the line before uninstalling ChatGPT.

-- Keep ChatGPT's own title-bar buttons hidden while Hyprland manages the window.
o.window({ class = "^chatgpt$", initial_title = "^ChatGPT$" }, {
  suppress_event = "fullscreen maximize",
  fullscreen_state = "0 2",
  sync_fullscreen = false,
})

-- Let the workspace layout finish changing before reading the actual mode.
local pending = false
local function refresh_controls()
  if pending then return end
  pending = true
  hl.timer(function()
    pending = false
    for _, w in ipairs(hl.get_windows()) do
      if w.mapped and w.class == "chatgpt" and w.initial_title == "ChatGPT"
          and w.fullscreen_client ~= 2 and w.fullscreen ~= nil then
        hl.dispatch(hl.dsp.window.fullscreen_state({
          window = w, internal = w.fullscreen, client = 2, action = "set",
        }))
      end
    end
  end, { type = "oneshot", timeout = 10 })
end

local function changed(w)
  if w and w.class == "chatgpt" and w.initial_title == "ChatGPT" then
    refresh_controls()
  end
end
hl.on("window.fullscreen", changed)
hl.on("window.update_state", changed)
hl.on("window.move_to_workspace", changed)
