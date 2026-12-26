#include "dial_engine.hpp"
#include "hid_led.hpp"
#include "layouts.hpp"

#include <cmath>
#include <cstdio>
#include <cstdlib>

#define REQUIRE(cond)                                                          \
  do {                                                                         \
    if (!(cond)) {                                                             \
      std::fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);     \
      std::abort();                                                            \
    }                                                                          \
  } while (0)

using namespace asus_dialpad;

namespace {

constexpr TouchpadCalibration kPx13Cal = {
    .min_x = 0,
    .max_x = 3911,
    .res_x = 31,
    .min_y = 0,
    .max_y = 2382,
    .res_y = 32,
};

int32_t mm_to_x(double mm) { return static_cast<int32_t>(std::lround(mm * kPx13Cal.res_x)); }
int32_t mm_to_y(double mm) { return static_cast<int32_t>(std::lround(mm * kPx13Cal.res_y)); }

void test_device_layout_matching() {
  const auto* l1 = match_device_layout("ASCP1A03:00 093A:3034", 0x093A, 0x3034);
  REQUIRE(l1 != nullptr && std::string_view(l1->name) == "H75");

  const auto* l2 = match_device_layout("ASCP1A01:00 093A:3014", 0x093A, 0x3014);
  REQUIRE(l2 != nullptr && std::string_view(l2->name) == "H96");

  const auto* l3 = match_device_layout("UNRELATED Touchpad", 0x06CB, 0x0001);
  REQUIRE(l3 == nullptr);
  std::puts("[PASS] test_device_layout_matching");
}

void test_led_protocol_encoding() {
  REQUIRE((encode_led_on() == std::array<uint8_t, 5>{0x0D, 0x14, 0x03, 0x51, 0xAD}));
  REQUIRE((encode_led_off() == std::array<uint8_t, 5>{0x0D, 0x14, 0x03, 0x50, 0xAD}));
  REQUIRE((encode_led_resume() == std::array<uint8_t, 5>{0x0D, 0x14, 0x03, 0x60, 0xAD}));
  REQUIRE((encode_led_suspend() == std::array<uint8_t, 5>{0x0D, 0x14, 0x03, 0x61, 0xAD}));
  REQUIRE((encode_led_brightness(1) == std::array<uint8_t, 5>{0x0D, 0x14, 0x03, 0x41, 0xAD}));
  REQUIRE((encode_led_brightness(0x1F) == std::array<uint8_t, 5>{0x0D, 0x14, 0x03, 0x4F, 0xAD}));

  auto st = decode_led_status({0x0D, 0x71, 0x03, 0x01, 0x10});
  REQUIRE(st.has_value() && st->on && !st->suspended && st->version == 1);

  auto bad = decode_led_status({0x0D, 0x00, 0x00, 0x00, 0x00});
  REQUIRE(!bad.has_value());
  std::puts("[PASS] test_led_protocol_encoding");
}

void test_top_right_swipe_toggle() {
  DialEngine eng(kLayoutH75, kPx13Cal);
  REQUIRE(!eng.is_active());

  std::array<RawSlotState, kMaxSlots> slots{};
  // Touch down in top-right switch zone (120 mm, 3 mm)
  slots[0] = {10, mm_to_x(120.0), mm_to_y(3.0), 0};
  auto out1 = eng.process_frame(1'000'000, slots, 5, false);
  REQUIRE(out1.active_pass_count == 0);
  REQUIRE(out1.dial_events.empty());

  // Swipe down-left by ~18.4 mm to (107 mm, 16 mm)
  slots[0] = {10, mm_to_x(107.0), mm_to_y(16.0), 0};
  auto out2 = eng.process_frame(1'080'000, slots, 5, false);
  REQUIRE(out2.active_pass_count == 0);
  REQUIRE(eng.is_active());
  REQUIRE(out2.dial_events.size() == 1);
  REQUIRE(out2.dial_events[0].type == DialEventType::Toggle && out2.dial_events[0].value == 1);

  // Lift
  slots[0] = {-1, 0, 0, 0};
  eng.process_frame(1'120'000, slots, 5, false);
  std::puts("[PASS] test_top_right_swipe_toggle");
}

void test_clockwise_and_ccw_rotation_with_mixed_passthrough() {
  DialEngine eng(kLayoutH75, kPx13Cal);
  eng.set_active(true);

  std::array<RawSlotState, kMaxSlots> slots{};
  // Slot 1 is a normal finger outside the dial zone (80 mm, 45 mm) -> must pass through!
  slots[1] = {20, mm_to_x(80.0), mm_to_y(45.0), 0};

  // Trace 90 degrees clockwise around H75 center (17.3, 16.6) at radius 12 mm:
  // In touchpad coordinates (+X right, +Y down), CW = increasing angle (-90 deg -> 0 deg)
  int cw_steps = 0;
  for (int deg = -90; deg <= 0; deg += 5) {
    double rad = deg * 3.14159265358979323846 / 180.0;
    double x = kLayoutH75.center_x_mm + 12.0 * std::cos(rad);
    double y = kLayoutH75.center_y_mm + 12.0 * std::sin(rad);
    slots[0] = {21, mm_to_x(x), mm_to_y(y), 0};
    auto out = eng.process_frame(2'000'000 + static_cast<uint64_t>((deg + 90) * 1000),
                                 slots, 5, false);
    REQUIRE(out.active_pass_count == 1);
    REQUIRE(out.primary_pass_slot == 1);
    for (const auto& ev : out.dial_events) {
      if (ev.type == DialEventType::Rotate) cw_steps += ev.value;
    }
  }
  REQUIRE(cw_steps == 4);  // 90 deg / 20 deg per step = 4 steps

  // Now trace 65 degrees counter-clockwise (0 deg -> -65 deg) to clear integer quantization at 60 deg
  int ccw_steps = 0;
  for (int deg = 0; deg >= -65; deg -= 5) {
    double rad = deg * 3.14159265358979323846 / 180.0;
    double x = kLayoutH75.center_x_mm + 12.0 * std::cos(rad);
    double y = kLayoutH75.center_y_mm + 12.0 * std::sin(rad);
    slots[0] = {21, mm_to_x(x), mm_to_y(y), 0};
    auto out = eng.process_frame(2'500'000 + static_cast<uint64_t>((-deg) * 1000),
                                 slots, 5, false);
    for (const auto& ev : out.dial_events) {
      if (ev.type == DialEventType::Rotate) ccw_steps += ev.value;
    }
  }
  REQUIRE(ccw_steps == -3);  // -65 deg / 20 deg = -3 steps
  std::puts("[PASS] test_clockwise_and_ccw_rotation_with_mixed_passthrough");
}

void test_center_tap_click_and_long_press() {
  DialEngine eng(kLayoutH75, kPx13Cal);
  eng.set_active(true);

  std::array<RawSlotState, kMaxSlots> slots{};
  // Quick center tap
  slots[0] = {30, mm_to_x(17.3), mm_to_y(16.6), 0};
  eng.process_frame(3'000'000, slots, 5, false);
  slots[0] = {-1, 0, 0, 0};
  auto out_tap = eng.process_frame(3'100'000, slots, 5, false);
  REQUIRE(out_tap.dial_events.size() == 2);
  REQUIRE(out_tap.dial_events[0].type == DialEventType::Press);
  REQUIRE(out_tap.dial_events[1].type == DialEventType::Release);

  // Center long-press via poll_timers
  slots[0] = {31, mm_to_x(17.3), mm_to_y(16.6), 0};
  eng.process_frame(4'000'000, slots, 5, false);
  REQUIRE(eng.next_timer_us() == 4'550'000);
  auto lp = eng.poll_timers(4'600'000);
  REQUIRE(lp.size() == 1 && lp[0].type == DialEventType::LongPress);
  slots[0] = {-1, 0, 0, 0};
  auto out_after_lp = eng.process_frame(4'700'000, slots, 5, false);
  REQUIRE(out_after_lp.dial_events.empty());

  // Physical clickpad press in center suppresses BTN_LEFT and emits Press/Release
  slots[0] = {32, mm_to_x(17.3), mm_to_y(16.6), 0};
  auto out_click_down = eng.process_frame(5'000'000, slots, 5, true);
  REQUIRE(!out_click_down.pass_left_btn);
  REQUIRE(out_click_down.dial_events.size() == 1 &&
          out_click_down.dial_events[0].type == DialEventType::Press);
  auto out_click_up = eng.process_frame(5'080'000, slots, 5, false);
  REQUIRE(!out_click_up.pass_left_btn);
  REQUIRE(out_click_up.dial_events.size() == 1 &&
          out_click_up.dial_events[0].type == DialEventType::Release);
  std::puts("[PASS] test_center_tap_click_and_long_press");
}

}  // namespace

int main() {
  test_device_layout_matching();
  test_led_protocol_encoding();
  test_top_right_swipe_toggle();
  test_clockwise_and_ccw_rotation_with_mixed_passthrough();
  test_center_tap_click_and_long_press();
  std::puts("All asus-dialpad C++ unit tests passed.");
  return 0;
}
