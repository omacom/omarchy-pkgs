#include "hid_led.hpp"

#include <cerrno>
#include <chrono>
#include <fcntl.h>
#include <linux/hidraw.h>
#include <sys/ioctl.h>
#include <thread>
#include <unistd.h>

namespace asus_dialpad {

namespace {
constexpr auto kSettleDelay = std::chrono::milliseconds(50);
}

HidLedController::HidLedController(std::string hidraw_path)
    : path_(std::move(hidraw_path)) {}

HidLedController::~HidLedController() {
  close();
}

bool HidLedController::open() {
  if (fd_ >= 0) return true;
  if (path_.empty()) return false;
  fd_ = ::open(path_.c_str(), O_RDWR | O_CLOEXEC);
  return fd_ >= 0;
}

void HidLedController::close() {
  if (fd_ >= 0) {
    ::close(fd_);
    fd_ = -1;
  }
}

bool HidLedController::send_feature(const std::array<uint8_t, 5>& report) {
  if (fd_ < 0 && !open()) return false;
  std::array<uint8_t, 5> buf = report;
  for (int attempt = 0; attempt < 2; ++attempt) {
    int rc = ::ioctl(fd_, HIDIOCSFEATURE(buf.size()), buf.data());
    if (rc >= 0) {
      std::this_thread::sleep_for(kSettleDelay);
      return true;
    }
    if (errno != EINTR && errno != EAGAIN) {
      break;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(10));
  }
  return false;
}

bool HidLedController::recv_feature(std::array<uint8_t, 5>& report) {
  if (fd_ < 0 && !open()) return false;
  for (int attempt = 0; attempt < 2; ++attempt) {
    int rc = ::ioctl(fd_, HIDIOCGFEATURE(report.size()), report.data());
    if (rc >= 0) {
      return true;
    }
    if (errno != EINTR && errno != EAGAIN) {
      break;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(10));
  }
  return false;
}

bool HidLedController::set_on(bool on) {
  if (on) {
    // Ensure LED controller is not suspended before turning on.
    send_feature(encode_led_resume());
    return send_feature(encode_led_on());
  }
  return send_feature(encode_led_off());
}

bool HidLedController::set_brightness(uint8_t level) {
  return send_feature(encode_led_brightness(level));
}

bool HidLedController::resume() {
  return send_feature(encode_led_resume());
}

bool HidLedController::suspend() {
  return send_feature(encode_led_suspend());
}

std::optional<LedStatus> HidLedController::query_status() {
  if (!send_feature(encode_led_status_query())) {
    return std::nullopt;
  }
  std::array<uint8_t, 5> resp = {kLedReportId, 0, 0, 0, 0};
  if (!recv_feature(resp)) {
    return std::nullopt;
  }
  return decode_led_status(resp);
}

}  // namespace asus_dialpad
