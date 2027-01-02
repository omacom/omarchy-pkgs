#include "dial_engine.hpp"

#include <algorithm>
#include <cmath>

namespace asus_dialpad {

namespace {
constexpr double kPi = 3.14159265358979323846;
constexpr double kRadToDeg = 180.0 / kPi;
constexpr uint64_t kCenterLongPressUs = 550'000;
constexpr uint64_t kCenterTapMaxUs = 380'000;
constexpr uint64_t kSwitchLongPressUs = 750'000;
constexpr double kMinAngleRadiusMm = 3.0;
constexpr double kCenterPromoteMarginMm = 2.0;
constexpr double kLongPressJitterMm = 4.5;

double hypot2(double dx, double dy) {
  return std::sqrt(dx * dx + dy * dy);
}

double wrap_angle_rad(double d) {
  while (d > kPi) d -= 2.0 * kPi;
  while (d <= -kPi) d += 2.0 * kPi;
  return d;
}
}  // namespace

DialEngine::DialEngine(DialLayout layout, TouchpadCalibration cal)
    : layout_(layout), cal_(cal) {}

void DialEngine::set_active(bool active) {
  if (active_ == active) return;
  active_ = active;
  if (!active_) {
    for (auto& s : slots_) {
      if (s.role == SlotRole::DialCenter || s.role == SlotRole::DialRing) {
        s.role = SlotRole::SwitchConsumed;
      }
    }
    dial_click_held_ = false;
  }
}

void DialEngine::set_step_degrees(double deg) {
  if (deg >= 4.0 && deg <= 90.0) {
    layout_.step_degrees = deg;
  }
}

FrameOutput DialEngine::process_frame(
    uint64_t now_us,
    const std::array<RawSlotState, kMaxSlots>& raw_slots,
    int slot_count,
    bool phys_left_btn) {
  FrameOutput out;
  int count = std::min(slot_count, kMaxSlots);
  double tp_w = cal_.width_mm();

  bool any_dial_slot = false;
  bool any_dial_center = false;
  bool any_pass_slot = false;

  for (int i = 0; i < count; ++i) {
    const auto& raw = raw_slots[i];
    auto& st = slots_[i];
    bool is_down = raw.tracking_id >= 0;

    // Handle contact lift or tracking_id change
    if (!is_down || (st.role != SlotRole::Inactive && st.tracking_id != raw.tracking_id)) {
      if (st.role == SlotRole::DialCenter && !st.long_press_fired && !st.phys_click_consumed) {
        uint64_t held_us = now_us >= st.down_us ? (now_us - st.down_us) : 0;
        double moved = hypot2(st.last_x_mm - st.start_x_mm, st.last_y_mm - st.start_y_mm);
        if (held_us <= kCenterTapMaxUs && moved <= kLongPressJitterMm) {
          out.dial_events.push_back({DialEventType::Press, 1});
          out.dial_events.push_back({DialEventType::Release, 0});
        }
      }
      st = TrackedSlot{};
      if (!is_down) {
        continue;
      }
    }

    double x_mm = cal_.to_x_mm(raw.x);
    double y_mm = cal_.to_y_mm(raw.y);

    // New contact classification
    if (st.role == SlotRole::Inactive) {
      st.tracking_id = raw.tracking_id;
      st.down_us = now_us;
      st.start_x_mm = x_mm;
      st.start_y_mm = y_mm;
      st.last_x_mm = x_mm;
      st.last_y_mm = y_mm;

      if (layout_.in_switch_zone(x_mm, y_mm, tp_w)) {
        st.role = SlotRole::SwitchCandidate;
      } else if (active_ && layout_.in_dial_control_region(x_mm, y_mm)) {
        double r = hypot2(x_mm - layout_.center_x_mm, y_mm - layout_.center_y_mm);
        if (r <= layout_.inner_radius_mm) {
          st.role = SlotRole::DialCenter;
        } else {
          st.role = SlotRole::DialRing;
          if (r >= kMinAngleRadiusMm) {
            st.last_angle_rad = std::atan2(y_mm - layout_.center_y_mm,
                                           x_mm - layout_.center_x_mm);
            st.has_angle = true;
          }
        }
      } else {
        st.role = SlotRole::PassThrough;
      }
    } else {
      // Ongoing contact update
      double dx_step = x_mm - st.last_x_mm;
      double dy_step = y_mm - st.last_y_mm;
      double step_dist = hypot2(dx_step, dy_step);

      switch (st.role) {
        case SlotRole::SwitchCandidate: {
          double dx_total = x_mm - st.start_x_mm;
          double dy_total = y_mm - st.start_y_mm;
          double total_dist = hypot2(dx_total, dy_total);
          // ASUS dropdown switch gesture: swipe down-left from top-right corner >= 15mm
          if (total_dist >= layout_.switch_move_dist_mm &&
              dx_total <= -4.0 && dy_total >= 4.0) {
            active_ = !active_;
            st.role = SlotRole::SwitchConsumed;
            out.dial_events.push_back({DialEventType::Toggle, active_ ? 1 : 0});
          } else if (total_dist >= layout_.switch_move_dist_mm &&
                     (dx_total > -2.0 || dy_total < 0.0)) {
            // User moved away in a non-toggle direction; release back to touchpad
            st.role = SlotRole::PassThrough;
          }
          break;
        }
        case SlotRole::DialCenter: {
          double r = hypot2(x_mm - layout_.center_x_mm, y_mm - layout_.center_y_mm);
          if (!st.long_press_fired && r > layout_.inner_radius_mm + kCenterPromoteMarginMm) {
            // Smoothly promote outward drag from center onto dial ring
            st.role = SlotRole::DialRing;
            st.last_angle_rad = std::atan2(y_mm - layout_.center_y_mm,
                                           x_mm - layout_.center_x_mm);
            st.has_angle = true;
            st.accum_deg = 0.0;
          }
          break;
        }
        case SlotRole::DialRing: {
          if (step_dist >= layout_.jitter_dist_mm) {
            double rx = x_mm - layout_.center_x_mm;
            double ry = y_mm - layout_.center_y_mm;
            double r = hypot2(rx, ry);
            if (r >= kMinAngleRadiusMm) {
              double angle = std::atan2(ry, rx);
              if (st.has_angle) {
                double dtheta = wrap_angle_rad(angle - st.last_angle_rad);
                // Ignore unrealistic instantaneous jumps (> 90 deg in a single 4ms frame)
                if (std::abs(dtheta) < (kPi * 0.5)) {
                  double delta_deg = dtheta * kRadToDeg;
                  if ((st.accum_deg > 0.0 && delta_deg < 0.0) ||
                      (st.accum_deg < 0.0 && delta_deg > 0.0)) {
                    st.accum_deg = 0.0;
                  }
                  st.accum_deg += delta_deg;
                  int32_t steps = static_cast<int32_t>(st.accum_deg / layout_.step_degrees);
                  if (steps != 0) {
                    st.accum_deg -= static_cast<double>(steps) * layout_.step_degrees;
                    out.dial_events.push_back({DialEventType::Rotate, steps});
                  }
                }
              }
              st.last_angle_rad = angle;
              st.has_angle = true;
            }
          }
          break;
        }
        case SlotRole::SwitchConsumed:
        case SlotRole::PassThrough:
        case SlotRole::Inactive:
          break;
      }

      st.last_x_mm = x_mm;
      st.last_y_mm = y_mm;
    }

    if (st.role == SlotRole::PassThrough) {
      any_pass_slot = true;
      out.pass_slots[i] = {i, raw.tracking_id, raw.x, raw.y, raw.tool_type};
      out.active_pass_count++;
      if (out.primary_pass_slot < 0) {
        out.primary_pass_slot = i;
      }
    } else {
      out.pass_slots[i] = {i, -1, 0, 0, 0};
      if (st.role == SlotRole::DialCenter) {
        any_dial_slot = true;
        any_dial_center = true;
      } else if (st.role == SlotRole::DialRing) {
        any_dial_slot = true;
      }
    }
  }

  // Also check timers on incoming frames
  auto timer_events = poll_timers(now_us);
  out.dial_events.insert(out.dial_events.end(), timer_events.begin(), timer_events.end());

  // Physical clickpad button handling:
  // If user physically clicks while interacting with the dial (and no passthrough fingers),
  // consume BTN_LEFT and translate into Dial Press/Release.
  bool left_rising = phys_left_btn && !prev_phys_left_btn_;
  bool left_falling = !phys_left_btn && prev_phys_left_btn_;
  prev_phys_left_btn_ = phys_left_btn;

  if (left_rising && active_ && any_dial_slot && !any_pass_slot) {
    dial_click_held_ = true;
    for (int i = 0; i < count; ++i) {
      if (slots_[i].role == SlotRole::DialCenter) {
        slots_[i].phys_click_consumed = true;
      }
    }
    out.dial_events.push_back({DialEventType::Press, 1});
  } else if (left_falling && dial_click_held_) {
    dial_click_held_ = false;
    out.dial_events.push_back({DialEventType::Release, 0});
  }

  // Suppress BTN_LEFT if dial click is active or finger is in dial center without passthrough
  out.pass_left_btn = phys_left_btn && !dial_click_held_ && !(any_dial_center && !any_pass_slot);
  return out;
}

std::vector<DialEvent> DialEngine::poll_timers(uint64_t now_us) {
  std::vector<DialEvent> events;
  for (auto& st : slots_) {
    if (st.role == SlotRole::DialCenter && !st.long_press_fired && !st.phys_click_consumed) {
      uint64_t held_us = now_us >= st.down_us ? (now_us - st.down_us) : 0;
      double moved = hypot2(st.last_x_mm - st.start_x_mm, st.last_y_mm - st.start_y_mm);
      if (held_us >= kCenterLongPressUs && moved <= kLongPressJitterMm) {
        st.long_press_fired = true;
        events.push_back({DialEventType::LongPress, 1});
      }
    } else if (st.role == SlotRole::SwitchCandidate) {
      uint64_t held_us = now_us >= st.down_us ? (now_us - st.down_us) : 0;
      double moved = hypot2(st.last_x_mm - st.start_x_mm, st.last_y_mm - st.start_y_mm);
      if (held_us >= kSwitchLongPressUs && moved <= kLongPressJitterMm) {
        active_ = !active_;
        st.role = SlotRole::SwitchConsumed;
        events.push_back({DialEventType::Toggle, active_ ? 1 : 0});
      }
    }
  }
  return events;
}

uint64_t DialEngine::next_timer_us() const {
  uint64_t earliest = 0;
  for (const auto& st : slots_) {
    uint64_t deadline = 0;
    if (st.role == SlotRole::DialCenter && !st.long_press_fired && !st.phys_click_consumed) {
      deadline = st.down_us + kCenterLongPressUs;
    } else if (st.role == SlotRole::SwitchCandidate) {
      deadline = st.down_us + kSwitchLongPressUs;
    }
    if (deadline != 0 && (earliest == 0 || deadline < earliest)) {
      earliest = deadline;
    }
  }
  return earliest;
}

}  // namespace asus_dialpad
