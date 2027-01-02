-- With exclusive_caps, a probe before the relay opens sees only VIDEO_OUTPUT.
-- A lingering user manager may precede graphical login by hours.
local runtime = os.getenv ("XDG_RUNTIME_DIR")
local monitor = Plugin.find ("file-monitor-api")
if not runtime or not monitor then return end
local socket = runtime .. "/omarchy-camera-relay.sock"
local pending

local function cancel ()
  if pending then
    monitor:call ("remove-watch", socket)
    pending = nil
  end
end

monitor:connect ("changed", function (_, path, _, kind)
  if pending and path == socket and kind == "created" then
    pending ()
  end
end)

SimpleEventHook {
  name = "monitor/v4l2/omarchy-camera-relay",
  after = "monitor/v4l2/create-device",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "create-v4l2-device" },
    },
  },
  execute = function (event)
    local props = event:get_data ("device-properties")
    if props["api.v4l2.path"] ~= "/dev/video50" or
        props["device.sysfs.path"] ~= "/devices/virtual/video4linux/video50" then
      return
    end

    cancel ()
    local parent = event:get_subject ()
    local id = event:get_data ("device-sub-id")
    local device = parent:get_managed_object (id)
    if not device then return end
    local info = device.properties
    local caps = tonumber (info["api.v4l2.cap.device-caps"])
    if info["api.v4l2.cap.driver"] ~= "v4l2 loopback" or
        info["api.v4l2.cap.card"] ~= "Front Camera" or not caps or (caps & 3) ~= 2 then
      return
    end

    pending = function ()
      if parent:get_managed_object (id) ~= device or device:get_managed_object (0) then
        return cancel ()
      end
      local current = tonumber (device.properties["api.v4l2.cap.device-caps"])
      if not current or (current & 3) ~= 2 then return cancel () end
      -- Reattach only the loopback listener. SPA queries its capabilities again.
      device:deactivate (Feature.SpaDevice.ENABLED)
      device:activate (Feature.SpaDevice.ENABLED)
      local updated = tonumber (device.properties["api.v4l2.cap.device-caps"])
      if updated and (updated & 1) ~= 0 then cancel () end
    end

    -- Subscribe before checking for a relay that started during the probe.
    monitor:call ("add-watch", socket, "")
    if GLib.access (socket, "f") then pending () end
  end,
}:register ()
