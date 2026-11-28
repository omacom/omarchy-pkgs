#pragma once

#include <linux/input.h>

#include <cstdint>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <unordered_map>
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
  std::string id;        // e.g. "event12"
  std::string name;      // e.g. "Steam Controller"
  std::string vendor;    // 4-char lowercase hex, e.g. "28de"
  std::string product;   // 4-char lowercase hex, e.g. "1302"
  std::string transport; // "usb", "bluetooth", or "other"
  std::optional<int> battery;
  std::string battery_status;
};

struct AxisRange {
  int32_t minimum = -32768;
  int32_t maximum = 32767;
  int32_t flat = 0;
};

class AxisTracker {
 public:
  void set_range(uint16_t code, AxisRange range);
  // Returns true if this EV_ABS event represents deliberate user activity.
  // The first sample on a non-hat axis establishes its resting baseline.
  bool on_abs_event(uint16_t code, int32_t value);
  void clear();

 private:
  struct AxisState {
    bool initialized = false;
    int32_t baseline = 0;
    int32_t last_value = 0;
  };

  std::unordered_map<uint16_t, AxisRange> ranges_;
  std::unordered_map<uint16_t, AxisState> states_;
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

bool test_bit(std::span<const unsigned long> bits, unsigned int bit) noexcept;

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

// Returns true if a NUL-separated kernel uevent payload concerns input or power_supply.
bool uevent_is_relevant(std::string_view payload) noexcept;

std::string transport_name(uint16_t bustype);
std::string hex_id(uint16_t value);
std::string json_escape(std::string_view input);
std::string serialize_state_json(pid_t pid,
                                 bool active,
                                 const std::vector<ControllerState>& controllers);

std::optional<pid_t> parse_pid_string(std::string_view content) noexcept;
bool is_steam_process_comm(std::string_view comm) noexcept;
bool is_steam_running(std::string_view home_dir, std::string_view proc_root = "/proc");

std::optional<BatteryInfo> read_controller_battery(
    std::string_view event_name, std::string_view sys_root = "/sys");

bool write_file_atomic(std::string_view path, std::string_view content);

}  // namespace omarchy::gamepad
