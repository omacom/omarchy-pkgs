#pragma once

#include <linux/input.h>

#include <cstdint>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace omarchy::gamepad {

class UniqueFd {
 public:
  UniqueFd() noexcept = default;
  explicit UniqueFd(int fd) noexcept : fd_(fd) {}
  ~UniqueFd() noexcept;

  UniqueFd(const UniqueFd&) = delete;
  UniqueFd& operator=(const UniqueFd&) = delete;

  UniqueFd(UniqueFd&& other) noexcept;
  UniqueFd& operator=(UniqueFd&& other) noexcept;

  [[nodiscard]] int get() const noexcept { return fd_; }
  [[nodiscard]] bool valid() const noexcept { return fd_ >= 0; }
  void reset(int fd = -1) noexcept;

 private:
  int fd_ = -1;
};

struct BatteryInfo {
  int capacity = -1;  // 0..100, or -1 if unavailable
  std::string status;
};

struct ControllerState {
  std::string id;         // e.g. "event12"
  std::string name;       // e.g. "Steam Controller"
  std::string vendor;     // 4-char lowercase hex, e.g. "28de"
  std::string product;    // 4-char lowercase hex, e.g. "1304"
  std::string transport;  // "usb", "bluetooth", or "other"
  std::optional<int> battery;
  std::string battery_status;
};

struct AxisRange {
  int32_t minimum = -32768;
  int32_t maximum = 32767;
  int32_t flat = 0;
};

enum class TouchPadProfile {
  kNone,
  kSteam2015,      // 28de:1102/1142: BTN_THUMB/THUMB2 + ABS_HAT0X/Y + ABS_RX/RY
  kSteamDeckIbex,  // 28de:1205/1302..1305: ABS_HAT0X/Y + ABS_HAT1X/Y
};

class AxisTracker {
 public:
  void set_has_rx_ry(bool has_rx_ry) noexcept { has_rx_ry_ = has_rx_ry; }
  void set_range(uint16_t code, AxisRange range);
  void seed_axis(uint16_t code, AxisRange range, int32_t current_value);
  void resync_value(uint16_t code, int32_t current_value);
  // Returns true if this EV_ABS event represents deliberate user activity.
  bool on_abs_event(uint16_t code, int32_t value);
  [[nodiscard]] bool has_displaced() const noexcept;
  [[nodiscard]] bool has_displaced_chord_axis(
      TouchPadProfile profile) const noexcept;
  void clear();

 private:
  struct AxisState {
    bool initialized = false;
    bool displaced = false;
    int32_t baseline = 0;
    int32_t last_value = 0;
  };

  bool has_rx_ry_ = false;
  std::unordered_map<uint16_t, AxisRange> ranges_;
  std::unordered_map<uint16_t, AxisState> states_;
};

struct EventAction {
  bool activity = false;
  bool launch_guide = false;
  bool need_resync = false;
};

class DeviceInputState {
 public:
  static constexpr int64_t kGuideShortPressMaxMs = 1000;

  void set_touch_pad_profile(TouchPadProfile profile) noexcept {
    touch_pad_profile_ = profile;
  }
  AxisTracker& tracker() noexcept { return tracker_; }
  const AxisTracker& tracker() const noexcept { return tracker_; }

  EventAction on_event(const struct input_event& ev, int64_t now_ms);
  void resync_keys(std::span<const unsigned long> key_state_bits);
  [[nodiscard]] bool has_held_input() const noexcept;
  void clear();

 private:
  [[nodiscard]] bool is_chord_key(uint16_t code) const noexcept;
  [[nodiscard]] bool is_chord_axis(uint16_t code) const noexcept;

  AxisTracker tracker_;
  std::unordered_set<uint16_t> held_keys_;
  bool dropping_sync_ = false;
  TouchPadProfile touch_pad_profile_ = TouchPadProfile::kNone;
  std::optional<int64_t> guide_press_ms_;
  bool guide_chord_used_ = false;
};

enum class GraceExpiryAction {
  kNone,
  kExtend,
  kDeactivate,
};

class ActivityController {
 public:
  static constexpr int64_t kDefaultMaxHeldExtendMs = 5 * 60 * 1000;

  explicit ActivityController(
      int64_t grace_ms = 60000,
      int64_t max_held_extend_ms = kDefaultMaxHeldExtendMs) noexcept
      : grace_ms_(grace_ms), max_held_extend_ms_(max_held_extend_ms) {}

  [[nodiscard]] bool active() const noexcept { return active_; }
  [[nodiscard]] int64_t grace_ms() const noexcept { return grace_ms_; }

  // Returns true if active_ transitioned from false to true.
  bool on_activity(int64_t now_ms) noexcept;
  GraceExpiryAction on_grace_expired(int64_t now_ms,
                                     bool any_held,
                                     uint64_t expirations,
                                     int64_t* next_timer_ms = nullptr) noexcept;
  // Returns true if active_ transitioned from true to false.
  bool deactivate() noexcept;

 private:
  int64_t grace_ms_ = 60000;
  int64_t max_held_extend_ms_ = kDefaultMaxHeldExtendMs;
  bool active_ = false;
  int64_t last_event_ms_ = 0;
};

class LaunchDebouncer {
 public:
  explicit LaunchDebouncer(int64_t cooldown_ms = 3000) noexcept
      : cooldown_ms_(cooldown_ms) {}

  bool allow(int64_t now_ms) noexcept;

 private:
  int64_t cooldown_ms_ = 3000;
  int64_t last_launch_ms_ = -1;
};

enum class UeventKind {
  kNone,
  kInput,
  kPowerSupply,
};

struct CliOptions {
  std::string state_path;
  int grace_seconds = 60;
  bool show_help = false;
};

bool parse_cli_args(int argc,
                    const char* const* argv,
                    CliOptions& out,
                    std::string& error);

bool is_event_device_name(std::string_view name) noexcept;
bool test_bit(std::span<const unsigned long> bits, unsigned int bit) noexcept;
int64_t input_event_time_ms(const struct input_event& ev,
                            int64_t fallback_ms) noexcept;
std::optional<uid_t> parse_seat_active_uid(std::string_view content) noexcept;
bool posix_acl_allows_uid(std::span<const uint8_t> acl_xattr,
                          uid_t uid) noexcept;

// Classifies an evdev device from its capability bitmasks.
// Accepts gamepads/joysticks and rejects accelerometers, mice, and keyboards.
bool is_gamepad_caps(std::span<const unsigned long> ev_bits,
                     std::span<const unsigned long> key_bits,
                     std::span<const unsigned long> abs_bits,
                     std::span<const unsigned long> prop_bits) noexcept;

// Returns true if an evdev event should count as deliberate gamepad activity.
bool is_activity_event(const struct input_event& ev, AxisTracker& tracker);

// Returns true if an evdev event is a Guide / Steam button press.
bool is_guide_button_press(const struct input_event& ev) noexcept;

// Classifies a NUL-separated kernel uevent payload.
UeventKind classify_uevent(std::string_view payload) noexcept;
bool uevent_is_relevant(std::string_view payload) noexcept;

std::string transport_name(uint16_t bustype);
std::string hex_id(uint16_t value);
std::string json_escape(std::string_view input);
std::string serialize_state_json(
    pid_t pid,
    bool active,
    const std::vector<ControllerState>& controllers);

std::optional<pid_t> parse_pid_string(std::string_view content) noexcept;
bool is_steam_process_comm(std::string_view comm) noexcept;
bool is_proc_stat_alive(std::string_view stat_content) noexcept;
bool is_steam_running(std::string_view home_dir,
                      std::string_view proc_root = "/proc");

std::optional<BatteryInfo> read_controller_battery(
    std::string_view event_name, std::string_view sys_root = "/sys");

bool write_file_atomic(std::string_view path, std::string_view content);

}  // namespace omarchy::gamepad
