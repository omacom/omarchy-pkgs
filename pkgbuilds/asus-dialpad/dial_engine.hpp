#pragma once

#include "layouts.hpp"

#include <array>
#include <cstdint>
#include <vector>

namespace asus_dialpad {

inline constexpr int kMaxSlots = 16;

enum class DialEventType {
  Toggle,
  Rotate,
  Press,
  Release,
  LongPress,
};

struct DialEvent {
  DialEventType type;
  int32_t value = 0;  // Toggle: 0/1; Rotate: +CW / -CCW steps
};

struct TouchpadCalibration {
  int32_t min_x = 0;
  int32_t max_x = 3911;
  int32_t res_x = 31;  // units/mm
  int32_t min_y = 0;
  int32_t max_y = 2382;
  int32_t res_y = 32;  // units/mm

  double width_mm() const {
    return res_x > 0 ? static_cast<double>(max_x - min_x) / static_cast<double>(res_x) : 124.2;
  }
  double height_mm() const {
    return res_y > 0 ? static_cast<double>(max_y - min_y) / static_cast<double>(res_y) : 75.6;
  }
  double to_x_mm(int32_t raw_x) const {
    return res_x > 0 ? static_cast<double>(raw_x - min_x) / static_cast<double>(res_x) : 0.0;
  }
  double to_y_mm(int32_t raw_y) const {
    return res_y > 0 ? static_cast<double>(raw_y - min_y) / static_cast<double>(res_y) : 0.0;
  }
};

struct RawSlotState {
  int32_t tracking_id = -1;
  int32_t x = 0;
  int32_t y = 0;
  int32_t tool_type = 0;
};

struct PassthroughSlot {
  int slot_index = 0;
  int32_t tracking_id = -1;
  int32_t x = 0;
  int32_t y = 0;
  int32_t tool_type = 0;
};

struct FrameOutput {
  std::vector<DialEvent> dial_events;
  std::array<PassthroughSlot, kMaxSlots> pass_slots{};
  int active_pass_count = 0;
  int primary_pass_slot = -1;
  bool pass_left_btn = false;
};

class DialEngine {
 public:
  DialEngine(DialLayout layout, TouchpadCalibration cal);

  bool is_active() const { return active_; }
  void set_active(bool active);
  void set_step_degrees(double deg);

  // Feed a complete SYN_REPORT snapshot of all slots + physical clickpad state.
  FrameOutput process_frame(uint64_t now_us,
                            const std::array<RawSlotState, kMaxSlots>& raw_slots,
                            int slot_count,
                            bool phys_left_btn);

  // Called periodically (e.g., via timerfd) so stationary long-presses fire
  // even when no new touch movement frames arrive.
  std::vector<DialEvent> poll_timers(uint64_t now_us);

  // Next deadline in microseconds (0 if no timer needed).
  uint64_t next_timer_us() const;

 private:
  enum class SlotRole {
    Inactive,
    PassThrough,
    SwitchCandidate,
    SwitchConsumed,
    DialCenter,
    DialRing,
  };

  struct TrackedSlot {
    SlotRole role = SlotRole::Inactive;
    int32_t tracking_id = -1;
    uint64_t down_us = 0;
    double start_x_mm = 0.0;
    double start_y_mm = 0.0;
    double last_x_mm = 0.0;
    double last_y_mm = 0.0;
    double last_angle_rad = 0.0;
    bool has_angle = false;
    double accum_deg = 0.0;
    bool long_press_fired = false;
    bool phys_click_consumed = false;
  };

  DialLayout layout_;
  TouchpadCalibration cal_;
  bool active_ = false;
  bool prev_phys_left_btn_ = false;
  bool dial_click_held_ = false;
  std::array<TrackedSlot, kMaxSlots> slots_{};
};

}  // namespace asus_dialpad
