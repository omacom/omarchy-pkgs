#pragma once

#include <array>
#include <cstdint>
#include <optional>
#include <string>

namespace asus_dialpad {

// Verified PixArt/ASUS Touchpad DialPad HID Feature Report (Report ID 0x0D).
inline constexpr uint8_t kLedReportId = 0x0D;

struct LedStatus {
  bool on = false;
  bool suspended = false;
  uint8_t version = 0;
};

inline constexpr std::array<uint8_t, 5> encode_led_on() {
  return {kLedReportId, 0x14, 0x03, 0x51, 0xAD};
}

inline constexpr std::array<uint8_t, 5> encode_led_off() {
  return {kLedReportId, 0x14, 0x03, 0x50, 0xAD};
}

inline constexpr std::array<uint8_t, 5> encode_led_resume() {
  return {kLedReportId, 0x14, 0x03, 0x60, 0xAD};
}

inline constexpr std::array<uint8_t, 5> encode_led_suspend() {
  return {kLedReportId, 0x14, 0x03, 0x61, 0xAD};
}

inline constexpr std::array<uint8_t, 5> encode_led_brightness(uint8_t level) {
  return {kLedReportId, 0x14, 0x03, static_cast<uint8_t>(0x40 | (level & 0x0F)), 0xAD};
}

inline constexpr std::array<uint8_t, 5> encode_led_status_query() {
  return {kLedReportId, 0x05, 0x03, 0x71, 0x03};
}

inline std::optional<LedStatus> decode_led_status(const std::array<uint8_t, 5>& buf) {
  if (buf[0] != kLedReportId || buf[1] != 0x71 || buf[2] != 0x03) {
    return std::nullopt;
  }
  uint16_t raw = static_cast<uint16_t>(buf[3]) | (static_cast<uint16_t>(buf[4]) << 8);
  LedStatus status;
  status.on = (raw & 0x0001) != 0;
  status.suspended = (raw & 0x0002) != 0;
  status.version = static_cast<uint8_t>((raw >> 12) & 0x0F);
  return status;
}

class HidLedController {
 public:
  explicit HidLedController(std::string hidraw_path);
  ~HidLedController();

  HidLedController(const HidLedController&) = delete;
  HidLedController& operator=(const HidLedController&) = delete;

  bool open();
  void close();
  bool is_open() const { return fd_ >= 0; }

  bool set_on(bool on);
  bool set_brightness(uint8_t level);
  bool resume();
  bool suspend();
  std::optional<LedStatus> query_status();

 private:
  bool send_feature(const std::array<uint8_t, 5>& report);
  bool recv_feature(std::array<uint8_t, 5>& report);

  std::string path_;
  int fd_ = -1;
};

}  // namespace asus_dialpad
