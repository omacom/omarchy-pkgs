#include "omarchy-gamepadd.hpp"

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <array>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

namespace {

using namespace omarchy::gamepad;

// Always evaluate test conditions even if -DNDEBUG is supplied via CXXFLAGS.
#define CHECK(cond)                                                          \
  do {                                                                       \
    if (!(cond)) {                                                           \
      std::fprintf(stderr, "CHECK failed at %s:%d: %s\n", __FILE__, __LINE__, \
                   #cond);                                                   \
      std::abort();                                                          \
    }                                                                        \
  } while (0)

constexpr size_t kBitsPerLong = sizeof(unsigned long) * 8;
constexpr size_t words_for(unsigned int max_code) {
  return (max_code / kBitsPerLong) + 1;
}

template <size_t N>
void set_bit(std::array<unsigned long, N>& bits, unsigned int bit) {
  bits[bit / kBitsPerLong] |= (1UL << (bit % kBitsPerLong));
}

void write_text(const std::string& path, const std::string& content) {
  int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0600);
  CHECK(fd >= 0);
  ssize_t n = write(fd, content.data(), content.size());
  CHECK(n == static_cast<ssize_t>(content.size()));
  close(fd);
}

std::string read_text(const std::string& path) {
  int fd = open(path.c_str(), O_RDONLY);
  CHECK(fd >= 0);
  std::string out(2048, '\0');
  ssize_t n = read(fd, out.data(), out.size());
  CHECK(n >= 0);
  out.resize(static_cast<size_t>(n));
  close(fd);
  return out;
}

void test_gamepad_classification() {
  std::array<unsigned long, words_for(EV_MAX)> ev {};
  std::array<unsigned long, words_for(KEY_MAX)> key {};
  std::array<unsigned long, words_for(ABS_MAX)> abs {};
  std::array<unsigned long, words_for(INPUT_PROP_MAX)> prop {};

  // Standard Steam / Xbox / DualSense gamepad.
  set_bit(ev, EV_KEY);
  set_bit(ev, EV_ABS);
  set_bit(key, BTN_SOUTH);
  set_bit(key, BTN_MODE);
  set_bit(abs, ABS_X);
  CHECK(is_gamepad_caps(ev, key, abs, prop));

  // Motion sensor / IMU node must be rejected even if it had keys/abs.
  set_bit(prop, INPUT_PROP_ACCELEROMETER);
  CHECK(!is_gamepad_caps(ev, key, abs, prop));

  // Drawing tablets whose ExpressKeys alias BTN_GAMEPAD must be rejected.
  prop.fill(0);
  set_bit(key, BTN_STYLUS);
  CHECK(!is_gamepad_caps(ev, key, abs, prop));
  key.fill(0);
  set_bit(key, BTN_SOUTH);
  set_bit(key, BTN_TOOL_PEN);
  CHECK(!is_gamepad_caps(ev, key, abs, prop));

  // Standalone left Joy-Con (BTN_THUMBL + BTN_DPAD_UP + ABS_X/Y, no BTN_SOUTH).
  ev.fill(0);
  key.fill(0);
  abs.fill(0);
  prop.fill(0);
  set_bit(ev, EV_KEY);
  set_bit(ev, EV_ABS);
  set_bit(key, BTN_THUMBL);
  set_bit(key, BTN_DPAD_UP);
  set_bit(abs, ABS_X);
  set_bit(abs, ABS_Y);
  CHECK(is_gamepad_caps(ev, key, abs, prop));

  // Pure mouse (e.g. Steam Controller Puck lizard-mode mouse) must be rejected.
  ev.fill(0);
  key.fill(0);
  abs.fill(0);
  prop.fill(0);
  set_bit(ev, EV_KEY);
  set_bit(ev, EV_REL);
  set_bit(key, BTN_LEFT);
  set_bit(key, BTN_RIGHT);
  CHECK(!is_gamepad_caps(ev, key, abs, prop));

  // Pure keyboard must be rejected.
  ev.fill(0);
  key.fill(0);
  set_bit(ev, EV_KEY);
  set_bit(key, KEY_A);
  set_bit(key, KEY_ENTER);
  CHECK(!is_gamepad_caps(ev, key, abs, prop));

  // Out-of-bounds bit query must safely return false.
  CHECK(!test_bit(prop, 99999));

  CHECK(is_event_device_name("event0"));
  CHECK(is_event_device_name("event21"));
  CHECK(!is_event_device_name("event"));
  CHECK(!is_event_device_name("event21a"));
  CHECK(!is_event_device_name("js0"));
}

void test_axis_deadzone_and_steam_controller_hats() {
  AxisTracker tracker;
  // Seeded centered stick: first deliberate flick must count immediately.
  tracker.seed_axis(ABS_X, AxisRange{-32767, 32767, 0}, 0);
  CHECK(!tracker.has_displaced());

  struct input_event ev {};
  ev.type = EV_ABS;
  ev.code = ABS_X;
  ev.value = 20000;
  CHECK(is_activity_event(ev, tracker));
  CHECK(tracker.has_displaced());

  // Small jitter around held position shouldn't re-trigger; larger move should.
  ev.value = 20100;
  CHECK(!is_activity_event(ev, tracker));
  ev.value = 30000;
  CHECK(is_activity_event(ev, tracker));

  // Deliberate return to neutral refreshes grace and clears displaced flag.
  ev.value = 0;
  CHECK(is_activity_event(ev, tracker));
  CHECK(!tracker.has_displaced());

  // Off-center resting stick drift calibrated via seed_axis must stay quiet.
  tracker.seed_axis(ABS_Y, AxisRange{-32768, 32767, 128}, 1800);
  CHECK(!tracker.has_displaced());
  ev.code = ABS_Y;
  ev.value = 2400;
  CHECK(!is_activity_event(ev, tracker));
  ev.value = 1200;
  CHECK(!is_activity_event(ev, tracker));

  // Stick already held during hotplug keeps expected neutral baseline (0).
  tracker.seed_axis(ABS_RX, AxisRange{-32767, 32767, 0}, 28000);
  CHECK(tracker.has_displaced());
  ev.code = ABS_RX;
  ev.value = 0;
  CHECK(is_activity_event(ev, tracker));
  CHECK(!tracker.has_displaced());

  // Steam Controller Puck analog trackpad (ABS_HAT0X: -32767..32767) and
  // analog trigger (ABS_HAT2X: 0..32767) must apply analog deadzone, NOT
  // digital hat rules.
  tracker.seed_axis(ABS_HAT0X, AxisRange{-32767, 32767, 0}, 0);
  tracker.seed_axis(ABS_HAT2X, AxisRange{0, 32767, 0}, 0);

  ev.code = ABS_HAT0X;
  ev.value = 200;  // tiny trackpad noise
  CHECK(!is_activity_event(ev, tracker));
  ev.value = 20000;  // deliberate trackpad swipe
  CHECK(is_activity_event(ev, tracker));
  ev.value = 0;
  CHECK(is_activity_event(ev, tracker));

  ev.code = ABS_HAT2X;
  ev.value = 1;  // trigger rest wobble must not inhibit idle
  CHECK(!is_activity_event(ev, tracker));
  ev.value = 10000;  // deliberate trigger pull (>20% of 32767 = 6553)
  CHECK(is_activity_event(ev, tracker));
  CHECK(tracker.has_displaced());
  ev.value = 0;
  CHECK(is_activity_event(ev, tracker));
  CHECK(!tracker.has_displaced());

  // Standard discrete D-pad hat (-1..1) still counts immediately.
  tracker.seed_axis(ABS_HAT1X, AxisRange{-1, 1, 0}, 0);
  ev.code = ABS_HAT1X;
  ev.value = -1;
  CHECK(is_activity_event(ev, tracker));
  CHECK(tracker.has_displaced());
  ev.value = 0;
  CHECK(is_activity_event(ev, tracker));
  CHECK(!tracker.has_displaced());

  // First event on an unseeded axis that is already a fast flick must count.
  AxisTracker unseeded;
  unseeded.set_range(ABS_X, AxisRange{-32767, 32767, 0});
  ev.code = ABS_X;
  ev.value = 25000;
  CHECK(is_activity_event(ev, unseeded));
  CHECK(unseeded.has_displaced());

  // DualSense / DS4 unsigned stick range (0..255, neutral at 128) with ABS_RX
  // present so ABS_Z/ABS_RZ are triggers resting at 0.
  AxisTracker ps;
  ps.set_has_rx_ry(true);
  ps.seed_axis(ABS_X, AxisRange{0, 255, 0}, 128);
  ps.seed_axis(ABS_Y, AxisRange{0, 255, 0}, 255);  // held during hotplug
  ps.seed_axis(ABS_Z, AxisRange{0, 255, 0}, 0);    // trigger at rest
  CHECK(ps.has_displaced());  // from ABS_Y held at 255
  ev.code = ABS_Y;
  ev.value = 128;  // release held Y back to center
  CHECK(is_activity_event(ev, ps));
  CHECK(!ps.has_displaced());  // ABS_X at 128 and ABS_Z at 0 are at rest!

  ev.code = ABS_X;
  ev.value = 132;  // tiny drift around 128
  CHECK(!is_activity_event(ev, ps));
  CHECK(!ps.has_displaced());
  ev.value = 230;  // deliberate push right
  CHECK(is_activity_event(ev, ps));
  CHECK(ps.has_displaced());
  ev.value = 128;  // return to center
  CHECK(is_activity_event(ev, ps));
  CHECK(!ps.has_displaced());
  ev.value = 0;  // deliberate push full left
  CHECK(is_activity_event(ev, ps));
  CHECK(ps.has_displaced());
  ev.value = 128;  // return to center
  CHECK(is_activity_event(ev, ps));
  CHECK(!ps.has_displaced());

  ev.code = ABS_Z;
  ev.value = 10;  // trigger noise near 0
  CHECK(!is_activity_event(ev, ps));
  ev.value = 150;  // deliberate trigger pull
  CHECK(is_activity_event(ev, ps));
  CHECK(ps.has_displaced());
  ev.value = 0;
  CHECK(is_activity_event(ev, ps));
  CHECK(!ps.has_displaced());

  // Xbox One S / Series Bluetooth (no ABS_RX/ABS_RY): right stick maps to
  // ABS_Z/ABS_RZ (0..65535, neutral 32767) and triggers to ABS_BRAKE/ABS_GAS.
  AxisTracker xbox_bt;
  xbox_bt.seed_axis(ABS_X, AxisRange{0, 65535, 0}, 32768);
  xbox_bt.seed_axis(ABS_Z, AxisRange{0, 65535, 0}, 32768);
  xbox_bt.seed_axis(ABS_RZ, AxisRange{0, 65535, 0}, 0);  // held at hotplug
  xbox_bt.seed_axis(ABS_GAS, AxisRange{0, 1023, 0}, 0);
  CHECK(xbox_bt.has_displaced());  // from ABS_RZ held at 0
  ev.code = ABS_RZ;
  ev.value = 32767;
  CHECK(is_activity_event(ev, xbox_bt));
  CHECK(!xbox_bt.has_displaced());  // ABS_Z at 32768 is at rest!

  ev.code = ABS_Z;
  ev.value = 33000;  // mild drift around 32768
  CHECK(!is_activity_event(ev, xbox_bt));
  ev.value = 60000;  // deliberate right-stick push
  CHECK(is_activity_event(ev, xbox_bt));
  CHECK(xbox_bt.has_displaced());
  ev.value = 32768;
  CHECK(is_activity_event(ev, xbox_bt));
  CHECK(!xbox_bt.has_displaced());

  ev.code = ABS_GAS;
  ev.value = 20;
  CHECK(!is_activity_event(ev, xbox_bt));
  ev.value = 600;
  CHECK(is_activity_event(ev, xbox_bt));
  CHECK(xbox_bt.has_displaced());
  ev.value = 0;
  CHECK(is_activity_event(ev, xbox_bt));
  CHECK(!xbox_bt.has_displaced());
}

void test_device_input_state_guide_and_syn_dropped() {
  DeviceInputState state;
  state.tracker().seed_axis(ABS_X, AxisRange{-32767, 32767, 0}, 0);

  struct input_event ev {};

  // Short Guide tap launches on release, not on initial press.
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 1;
  auto act = state.on_event(ev, 1000);
  CHECK(act.activity);
  CHECK(!act.launch_guide);
  CHECK(state.has_held_input());

  ev.value = 0;
  act = state.on_event(ev, 1300);
  CHECK(act.activity);
  CHECK(act.launch_guide);
  CHECK(!state.has_held_input());

  // Long Guide hold (e.g. powering off wireless controller) must NOT launch.
  ev.value = 1;
  act = state.on_event(ev, 5000);
  CHECK(!act.launch_guide);
  ev.value = 0;
  act = state.on_event(ev, 7500);
  CHECK(act.activity);
  CHECK(!act.launch_guide);

  // Guide chord (Guide + South) must NOT launch Steam.
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10000).launch_guide);
  ev.code = BTN_SOUTH;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10100).launch_guide);
  ev.value = 0;
  CHECK(!state.on_event(ev, 10200).launch_guide);
  ev.code = BTN_MODE;
  ev.value = 0;
  CHECK(!state.on_event(ev, 10300).launch_guide);

  // Reverse-order chord (South already held before Guide tap) must NOT launch.
  ev.code = BTN_SOUTH;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10400).launch_guide);
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10450).launch_guide);
  ev.value = 0;
  CHECK(!state.on_event(ev, 10550).launch_guide);
  ev.code = BTN_SOUTH;
  ev.value = 0;
  CHECK(!state.on_event(ev, 10600).launch_guide);

  // D-pad EV_ABS chord (Guide + ABS_HAT0X) must NOT launch.
  state.tracker().seed_axis(ABS_HAT0X, AxisRange{-1, 1, 0}, 0);
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10700).launch_guide);
  ev.type = EV_ABS;
  ev.code = ABS_HAT0X;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10750).launch_guide);
  ev.value = 0;
  CHECK(!state.on_event(ev, 10800).launch_guide);
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 0;
  CHECK(!state.on_event(ev, 10850).launch_guide);

  // Pre-held D-pad direction before Guide tap must also be treated as a chord.
  ev.type = EV_ABS;
  ev.code = ABS_HAT0X;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10900).launch_guide);
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!state.on_event(ev, 10950).launch_guide);
  ev.value = 0;
  CHECK(!state.on_event(ev, 11050).launch_guide);
  ev.type = EV_ABS;
  ev.code = ABS_HAT0X;
  ev.value = 0;
  CHECK(!state.on_event(ev, 11100).launch_guide);

  // 2015 Steam Controller: capacitive trackpad touch (BTN_THUMB/BTN_THUMB2)
  // plus off-center trackpad coordinates (ABS_HAT0X/Y, ABS_RX/RY) resting or
  // moving slightly during a Guide tap must still launch, whereas a real button
  // or stick deflection (ABS_X) still counts as a chord.
  DeviceInputState sc2015;
  sc2015.set_touch_pad_profile(TouchPadProfile::kSteam2015);
  sc2015.tracker().set_has_rx_ry(true);
  sc2015.tracker().seed_axis(ABS_X, AxisRange{-32767, 32767, 0}, 0);
  sc2015.tracker().seed_axis(ABS_HAT0X, AxisRange{-32767, 32767, 0}, 0);
  sc2015.tracker().seed_axis(ABS_RX, AxisRange{-32767, 32767, 0}, 0);
  ev.type = EV_KEY;
  ev.code = BTN_THUMB;
  ev.value = 1;
  CHECK(!sc2015.on_event(ev, 20000).launch_guide);
  ev.type = EV_ABS;
  ev.code = ABS_HAT0X;
  ev.value = -20000;
  CHECK(!sc2015.on_event(ev, 20000).launch_guide);
  ev.type = EV_KEY;
  ev.code = BTN_THUMB2;
  ev.value = 1;
  CHECK(!sc2015.on_event(ev, 20010).launch_guide);
  ev.type = EV_ABS;
  ev.code = ABS_RX;
  ev.value = 20000;
  CHECK(!sc2015.on_event(ev, 20010).launch_guide);
  ev.type = EV_SYN;
  ev.code = SYN_REPORT;
  ev.value = 0;
  CHECK(!sc2015.on_event(ev, 20010).launch_guide);

  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!sc2015.on_event(ev, 20100).launch_guide);
  // Slight right-pad thumb drift while Guide is held must not cancel launch.
  ev.type = EV_ABS;
  ev.code = ABS_RX;
  ev.value = 26000;
  CHECK(!sc2015.on_event(ev, 20150).launch_guide);
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 0;
  CHECK(sc2015.on_event(ev, 20250).launch_guide);

  // Pushing the analog stick (ABS_X) before Guide still suppresses launch.
  ev.type = EV_ABS;
  ev.code = ABS_X;
  ev.value = 22000;
  CHECK(!sc2015.on_event(ev, 20280).launch_guide);
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!sc2015.on_event(ev, 20300).launch_guide);
  ev.value = 0;
  CHECK(!sc2015.on_event(ev, 20350).launch_guide);
  ev.type = EV_ABS;
  ev.code = ABS_X;
  ev.value = 0;
  CHECK(!sc2015.on_event(ev, 20360).launch_guide);

  // Real button chord on 2015 Steam Controller still suppresses launch.
  ev.type = EV_KEY;
  ev.code = BTN_SOUTH;
  ev.value = 1;
  CHECK(!sc2015.on_event(ev, 20400).launch_guide);
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!sc2015.on_event(ev, 20450).launch_guide);
  ev.value = 0;
  CHECK(!sc2015.on_event(ev, 20550).launch_guide);

  // Steam Deck / 2026 Steam Controller (IBEX): resting thumbs on trackpads
  // (ABS_HAT0X/Y, ABS_HAT1X/Y) must not suppress Guide, while right stick
  // (ABS_RX) still suppresses it.
  DeviceInputState ibex;
  ibex.set_touch_pad_profile(TouchPadProfile::kSteamDeckIbex);
  ibex.tracker().set_has_rx_ry(true);
  ibex.tracker().seed_axis(ABS_HAT0X, AxisRange{-32767, 32767, 0}, 0);
  ibex.tracker().seed_axis(ABS_HAT1Y, AxisRange{-32767, 32767, 0}, 0);
  ibex.tracker().seed_axis(ABS_RX, AxisRange{-32767, 32767, 0}, 0);
  ev.type = EV_ABS;
  ev.code = ABS_HAT0X;
  ev.value = -20000;
  CHECK(!ibex.on_event(ev, 30000).launch_guide);
  ev.code = ABS_HAT1Y;
  ev.value = 20000;
  CHECK(!ibex.on_event(ev, 30000).launch_guide);
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!ibex.on_event(ev, 30100).launch_guide);
  ev.value = 0;
  CHECK(ibex.on_event(ev, 30200).launch_guide);

  ev.type = EV_ABS;
  ev.code = ABS_RX;
  ev.value = 20000;
  CHECK(!ibex.on_event(ev, 30300).launch_guide);
  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 1;
  CHECK(!ibex.on_event(ev, 30350).launch_guide);
  ev.value = 0;
  CHECK(!ibex.on_event(ev, 30450).launch_guide);

  // Evdev timestamps distinguish a queued 2s hold from a short tap even if
  // read in a single stalled batch.
  struct input_event press_ev {};
  press_ev.input_event_sec = 100;
  press_ev.input_event_usec = 500000;
  press_ev.type = EV_KEY;
  press_ev.code = BTN_MODE;
  press_ev.value = 1;
  struct input_event release_ev {};
  release_ev.input_event_sec = 102;
  release_ev.input_event_usec = 600000;
  release_ev.type = EV_KEY;
  release_ev.code = BTN_MODE;
  release_ev.value = 0;
  CHECK(input_event_time_ms(press_ev, 999999) == 100500);
  CHECK(input_event_time_ms(release_ev, 999999) == 102600);
  CHECK(!state.on_event(press_ev, input_event_time_ms(press_ev, 999999))
             .launch_guide);
  CHECK(!state.on_event(release_ev, input_event_time_ms(release_ev, 999999))
             .launch_guide);

  // Key repeat (value=2) is ignored.
  ev.code = BTN_SOUTH;
  ev.value = 2;
  CHECK(!state.on_event(ev, 11000).activity);

  // SYN_DROPPED discards events until SYN_REPORT, cancels pending Guide, and
  // requests resync.
  ev.code = BTN_MODE;
  ev.value = 1;
  (void)state.on_event(ev, 12000);

  ev.type = EV_SYN;
  ev.code = SYN_DROPPED;
  ev.value = 0;
  act = state.on_event(ev, 12010);
  CHECK(!act.activity && !act.launch_guide && !act.need_resync);

  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 0;
  act = state.on_event(ev, 12020);
  CHECK(!act.activity && !act.launch_guide);

  ev.type = EV_SYN;
  ev.code = SYN_REPORT;
  ev.value = 0;
  act = state.on_event(ev, 12030);
  CHECK(act.need_resync);

  // Resyncing with BTN_MODE held must track held state without launching on
  // subsequent release.
  std::array<unsigned long, words_for(KEY_MAX)> key_bits {};
  set_bit(key_bits, BTN_MODE);
  state.resync_keys(key_bits);
  CHECK(state.has_held_input());

  ev.type = EV_KEY;
  ev.code = BTN_MODE;
  ev.value = 0;
  act = state.on_event(ev, 12100);
  CHECK(!act.launch_guide);
  CHECK(!state.has_held_input());
}

void test_activity_controller_held_and_stale_expiry() {
  ActivityController ctrl(60000, 180000);
  CHECK(!ctrl.active());
  CHECK(ctrl.on_activity(1000));
  CHECK(ctrl.active());

  // Stale epoll timerfd event (expirations == 0) must NOT clear active.
  CHECK(ctrl.on_grace_expired(61000, false, 0) == GraceExpiryAction::kNone);
  CHECK(ctrl.active());

  // Held input extends active up to the safety cap.
  int64_t next_ms = 0;
  CHECK(ctrl.on_grace_expired(61000, true, 1, &next_ms) ==
        GraceExpiryAction::kExtend);
  CHECK(next_ms == 60000);
  CHECK(ctrl.active());

  // Once continuous held duration hits cap without new events, deactivate.
  CHECK(ctrl.on_grace_expired(181000, true, 1, &next_ms) ==
        GraceExpiryAction::kDeactivate);
  CHECK(!ctrl.active());

  // Normal unheld expiry deactivates immediately.
  CHECK(ctrl.on_activity(200000));
  CHECK(ctrl.on_grace_expired(260000, false, 1) ==
        GraceExpiryAction::kDeactivate);
  CHECK(!ctrl.active());
}

void test_debouncer_uevent_and_cli() {
  LaunchDebouncer debouncer(3000);
  CHECK(debouncer.allow(1000));
  CHECK(!debouncer.allow(2000));
  CHECK(!debouncer.allow(3999));
  CHECK(debouncer.allow(4000));
  CHECK(!debouncer.allow(5000));

  const char input_uevent[] = "add@/devices/pci/input\0ACTION=add\0SUBSYSTEM=input\0";
  CHECK(classify_uevent(std::string_view(input_uevent, sizeof(input_uevent))) ==
        UeventKind::kInput);
  CHECK(uevent_is_relevant(std::string_view(input_uevent, sizeof(input_uevent))));

  const char ps_uevent[] = "change@/devices/ps\0SUBSYSTEM=power_supply\0";
  CHECK(classify_uevent(std::string_view(ps_uevent, sizeof(ps_uevent))) ==
        UeventKind::kPowerSupply);

  const char net_uevent[] = "add@/devices/virtual/net/veth0\0SUBSYSTEM=net\0";
  CHECK(classify_uevent(std::string_view(net_uevent, sizeof(net_uevent))) ==
        UeventKind::kNone);
  CHECK(!uevent_is_relevant(std::string_view(net_uevent, sizeof(net_uevent))));

  // CLI validation rejects bad flags/values instead of silently ignoring them.
  CliOptions opts;
  std::string err;
  const char* good_argv[] = {"omarchy-gamepadd", "--state-file", "/tmp/x.json",
                             "--grace-seconds", "45"};
  CHECK(parse_cli_args(5, good_argv, opts, err));
  CHECK(opts.state_path == "/tmp/x.json");
  CHECK(opts.grace_seconds == 45);
  CHECK(!opts.show_help);

  const char* bad_flag[] = {"omarchy-gamepadd", "--unknown"};
  CHECK(!parse_cli_args(2, bad_flag, opts, err));

  const char* bad_grace[] = {"omarchy-gamepadd", "--grace-seconds", "0"};
  CHECK(!parse_cli_args(3, bad_grace, opts, err));

  const char* missing_val[] = {"omarchy-gamepadd", "--state-file"};
  CHECK(!parse_cli_args(2, missing_val, opts, err));

  // Seat active UID parsing and POSIX ACL uaccess evaluation.
  CHECK(parse_seat_active_uid("IS_SEAT0=1\nACTIVE_UID=1000\nSESSIONS=1\n") ==
        1000u);
  CHECK(!parse_seat_active_uid("IS_SEAT0=1\nSESSIONS=1\n").has_value());

  struct AclBlob {
    uint32_t version;
    uint16_t tag1;
    uint16_t perm1;
    uint32_t id1;
    uint16_t tag2;
    uint16_t perm2;
    uint32_t id2;
  };
  AclBlob acl {2, 0x0001, 0x06, 0xFFFFFFFFu, 0x0002, 0x06, 1000u};
  std::array<uint8_t, sizeof(AclBlob)> raw_acl {};
  std::memcpy(raw_acl.data(), &acl, sizeof(acl));
  CHECK(posix_acl_allows_uid(raw_acl, 1000u));
  CHECK(!posix_acl_allows_uid(raw_acl, 1001u));
}

void test_json_utf8_and_atomic_write() {
  // Valid multibyte UTF-8 passes through; truncated/invalid bytes become U+FFFD.
  CHECK(json_escape("caf\xc3\xa9") == "caf\xc3\xa9");
  CHECK(json_escape(std::string_view("pad\xc3", 4)) == "pad\xef\xbf\xbd");
  CHECK(json_escape(std::string_view("bad\xff!", 5)) == "bad\xef\xbf\xbd!");

  ControllerState c1;
  c1.id = "event7";
  c1.name = "Valve \"Steam\"\nController\t\\2026";
  c1.vendor = hex_id(0x28de);
  c1.product = hex_id(0x1304);
  c1.transport = transport_name(BUS_USB);
  c1.battery = 87;
  c1.battery_status = "Discharging";

  ControllerState c2;
  c2.id = "event9";
  c2.name = "Xbox Wireless";
  c2.vendor = hex_id(0x045e);
  c2.product = hex_id(0x0b13);
  c2.transport = transport_name(BUS_BLUETOOTH);

  std::string json = serialize_state_json(4242, true, {c1, c2});
  CHECK(json.find("\"version\":1") != std::string::npos);
  CHECK(json.find("\"pid\":4242") != std::string::npos);
  CHECK(json.find("\"active\":true") != std::string::npos);
  CHECK(json.find("Valve \\\"Steam\\\"\\nController\\t\\\\2026") !=
        std::string::npos);
  CHECK(json.find("\"vendor\":\"28de\"") != std::string::npos);
  CHECK(json.find("\"battery\":87") != std::string::npos);
  CHECK(json.find("\"battery\":null") != std::string::npos);

  char tmpl[] = "/tmp/omarchy-gamepadd-test-XXXXXX";
  char* dir = mkdtemp(tmpl);
  CHECK(dir != nullptr);
  std::string state_file = std::string(dir) + "/sub/state.json";
  CHECK(write_file_atomic(state_file, json));
  CHECK(read_text(state_file) == json);

  unlink(state_file.c_str());
  rmdir((std::string(dir) + "/sub").c_str());
  rmdir(dir);
}

void test_steam_pid_and_battery_parsing() {
  CHECK(!parse_pid_string("").has_value());
  CHECK(!parse_pid_string("0").has_value());
  CHECK(!parse_pid_string("1").has_value());
  CHECK(!parse_pid_string("abc").has_value());
  CHECK(parse_pid_string(" 12345\n") == 12345);
  CHECK(is_steam_process_comm("steam\n"));
  CHECK(!is_steam_process_comm("steamwebhelper"));
  CHECK(!is_steam_process_comm("steam-runtime"));
  CHECK(is_proc_stat_alive("1234 (steam) S 1 1234 1234 0 -1"));
  CHECK(!is_proc_stat_alive("1234 (steam) Z 1 1234 1234 0 -1"));

  // Synthetic home + proc tree to test Steam detection without touching host.
  char tmpl[] = "/tmp/omarchy-steam-test-XXXXXX";
  char* root = mkdtemp(tmpl);
  CHECK(root != nullptr);

  std::string base(root);
  CHECK(mkdir((base + "/home").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/home/.steam").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/proc").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/proc/9999").c_str(), 0700) == 0);

  write_text(base + "/home/.steam/steam.pid", "9999\n");
  write_text(base + "/proc/9999/comm", "bash\n");
  CHECK(!is_steam_running(base + "/home", base + "/proc"));

  // Zombie steam process must not suppress launch.
  write_text(base + "/proc/9999/comm", "steam\n");
  write_text(base + "/proc/9999/stat", "9999 (steam) Z 1 9999 9999 0 -1\n");
  CHECK(!is_steam_running(base + "/home", base + "/proc"));

  // Live steam process owned by current user must be detected.
  write_text(base + "/proc/9999/stat", "9999 (steam) S 1 9999 9999 0 -1\n");
  CHECK(is_steam_running(base + "/home", base + "/proc"));

  // Synthetic sysfs tree matching real depth-2 hid-steam layout:
  // /sys/devices/usb3/0003:28DE:1304.0006/input/input39 (depth 0)
  // /sys/devices/usb3/0003:28DE:1304.0006/power_supply/steam-FXA... (depth 2)
  CHECK(mkdir((base + "/sys").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/sys/devices").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/sys/devices/usb3").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/sys/devices/usb3/0003:28DE:1304.0006").c_str(), 0700) ==
        0);
  CHECK(mkdir((base + "/sys/devices/usb3/0003:28DE:1304.0006/input").c_str(),
              0700) == 0);
  CHECK(mkdir((base + "/sys/devices/usb3/0003:28DE:1304.0006/input/input39")
                  .c_str(),
              0700) == 0);
  CHECK(mkdir((base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply")
                  .c_str(),
              0700) == 0);
  CHECK(mkdir((base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                      "steam-FXA99635047C7")
                  .c_str(),
              0700) == 0);
  CHECK(mkdir((base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                      "aaa-usb-port")
                  .c_str(),
              0700) == 0);
  CHECK(mkdir((base + "/sys/class").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/sys/class/input").c_str(), 0700) == 0);
  CHECK(mkdir((base + "/sys/class/input/event21").c_str(), 0700) == 0);
  CHECK(symlink(
            (base + "/sys/devices/usb3/0003:28DE:1304.0006/input/input39")
                .c_str(),
            (base + "/sys/class/input/event21/device").c_str()) == 0);

  // Non-battery supply sorted before the real battery must be ignored.
  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "aaa-usb-port/type",
             "USB\n");
  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "aaa-usb-port/scope",
             "Device\n");
  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "aaa-usb-port/capacity",
             "10\n");

  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "steam-FXA99635047C7/type",
             "Battery\n");
  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "steam-FXA99635047C7/scope",
             "Device\n");
  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "steam-FXA99635047C7/capacity",
             "74\n");
  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "steam-FXA99635047C7/status",
             "Discharging\n");

  auto batt = read_controller_battery("event21", base + "/sys");
  CHECK(batt.has_value());
  CHECK(batt->capacity == 74);
  CHECK(batt->status == "Discharging");

  // Out-of-range bogus capacity (-1) must be ignored, not clamped to 0.
  write_text(base + "/sys/devices/usb3/0003:28DE:1304.0006/power_supply/"
                    "steam-FXA99635047C7/capacity",
             "-1\n");
  CHECK(!read_controller_battery("event21", base + "/sys").has_value());

  // Traversal attempt must be rejected.
  CHECK(!read_controller_battery("../event21", base + "/sys").has_value());

  // Clean up synthetic tree.
  std::string cmd = "rm -rf '" + base + "'";
  CHECK(std::system(cmd.c_str()) == 0);
}

}  // namespace

int main() {
  test_gamepad_classification();
  test_axis_deadzone_and_steam_controller_hats();
  test_device_input_state_guide_and_syn_dropped();
  test_activity_controller_held_and_stale_expiry();
  test_debouncer_uevent_and_cli();
  test_json_utf8_and_atomic_write();
  test_steam_pid_and_battery_parsing();
  std::printf("All omarchy-gamepadd tests passed.\n");
  return 0;
}
