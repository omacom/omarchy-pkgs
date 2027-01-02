local hook, changed, ready, calls, watching
local socket = os.getenv ("XDG_RUNTIME_DIR") .. "/omarchy-camera-relay.sock"
local monitor = {}
function monitor:connect (_, callback) changed = callback end
function monitor:call (method, path)
  assert (path == socket)
  watching = method == "add-watch"
  return true
end
Plugin = { find = function () return monitor end }
function SimpleEventHook (spec)
  return { register = function () hook = spec.execute end }
end
function EventInterest () end
function Constraint () end
Feature = { SpaDevice = { ENABLED = 1 } }
GLib = {
  access = function (path)
    assert (path == socket)
    return ready
  end,
}
dofile (arg[1])
local function notify () changed (monitor, socket, nil, "created") end

local function probe (caps, path, exists)
  ready, calls = exists, ""
  local device = {
    properties = {
      ["api.v4l2.cap.driver"] = "v4l2 loopback",
      ["api.v4l2.cap.card"] = "Front Camera",
      ["api.v4l2.cap.device-caps"] = caps,
    },
    get_managed_object = function (self) return self.source end,
    deactivate = function () calls = calls .. "off" end,
    activate = function (self)
      calls = calls .. "on"
      self.properties["api.v4l2.cap.device-caps"] = "0x05200001"
    end,
  }
  local parent = { current = device, get_managed_object = function (self) return self.current end }
  hook {
    get_subject = function () return parent end,
    get_data = function (_, key)
      if key == "device-sub-id" then return 50 end
      return {
        ["api.v4l2.path"] = path or "/dev/video50",
        ["device.sysfs.path"] = "/devices/virtual/video4linux/video50",
      }
    end,
  }
  return parent
end

probe ("0x05200001")
notify ()
assert (calls == "", "already capture-capable")
probe ("0x05200002", "/dev/video51")
notify ()
assert (calls == "", "unrelated device")
probe ("0x05200002")
changed (monitor, "/unrelated", nil, "created")
changed (monitor, socket, nil, "deleted")
assert (watching and calls == "", "do not probe until the writer is ready")
notify ()
notify ()
assert (not watching and calls == "offon", "reprobe once after delayed login")
local parent = probe ("0x05200002")
parent.current = nil
notify ()
assert (calls == "", "removed device")
parent = probe ("0x05200002")
parent.current.source = {}
notify ()
assert (calls == "", "source appeared independently")
parent = probe ("0x05200002", nil, true)
assert (calls == "offon", "relay became ready during device creation")
notify ()
assert (calls == "offon", "capture-capable while node creation is pending")
