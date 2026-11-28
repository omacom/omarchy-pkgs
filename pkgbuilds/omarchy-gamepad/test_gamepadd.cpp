#include "omarchy-gamepadd.hpp"

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <array>
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

namespace {

using namespace omarchy::gamepad;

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
  assert(fd >= 0);
  ssize_t n = write(fd, content.data(), content.size());
  assert(n == static_cast<ssize_t>(content.size()));
  close(fd);
}

std::string read_text(const std::string& path) {
  int fd = open(path.c_str(), O_RDONLY);
  assert(fd >= 0);
  std::string out(1024, '\0');
  ssize_t n = read(fd, out.data(), out.size());
  assert(n >= 0);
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
  assert(is_gamepad_caps(ev, key, abs, prop));

  // Motion sensor / IMU node must be rejected even if it had keys/abs.
  set_bit(prop, INPUT_PROP_ACCELEROMETER);
  assert(!is_gamepad_caps(ev, key, abs, prop));

  // Pure mouse (e.g. Steam Controller lizard mode mouse) must be rejected.
  ev.fill(0);
  key.fill(0);
  abs.fill(0);
  prop.fill(0);
  set_bit(ev, EV_KEY);
  set_bit(ev, EV_REL);
  set_bit(key, BTN_LEFT);
  set_bit(key, BTN_RIGHT);
  assert(!is_gamepad_caps(ev, key, abs, prop));

  // Pure keyboard must be rejected.
  ev.fill(0);
  key.fill(0);
  set_bit(ev, EV_KEY);
  set_bit(key, KEY_A);
  set_bit(key, KEY_ENTER);
  assert(!is_gamepad_caps(ev, key, abs, prop));

  // Out-of-bounds bit query must safely return false.
  assert(!test_bit(prop, 99999));
}

void test_axis_deadzone_and_buttons() {
  AxisTracker tracker;
  tracker.set_range(ABS_X, AxisRange{-32768, 32767, 128});
  tracker.set_range(ABS_Z, AxisRange{0, 255, 0});

  struct input_event ev {};

  // First sample establishes resting baseline (off-center stick drift).
  ev.type = EV_ABS;
  ev.code = ABS_X;
  ev.value = 1800;
  assert(!is_activity_event(ev, tracker));

  // Small drift around resting position must not wake/inhibit idle.
  ev.value = 2400;
  assert(!is_activity_event(ev, tracker));
  ev.value = 1200;
  assert(!is_activity_event(ev, tracker));

  // Deliberate stick push (>20% of 65535 = 13107) must count as activity.
  ev.value = 20000;
  assert(is_activity_event(ev, tracker));

  // Resting jitter near held position shouldn't re-trigger unnecessarily; moving
  // further should.
  ev.value = 20100;
  assert(!is_activity_event(ev, tracker));
  ev.value = 30000;
  assert(is_activity_event(ev, tracker));

  // Trigger pull from 0 -> 100 (>20% of 255 = 51).
  ev.code = ABS_Z;
  ev.value = 0;
  assert(!is_activity_event(ev, tracker));
  ev.value = 10;
  assert(!is_activity_event(ev, tracker));
  ev.value = 120;
  assert(is_activity_event(ev, tracker));

  // D-pad hat press counts immediately.
  ev.code = ABS_HAT0X;
  ev.value = -1;
  assert(is_activity_event(ev, tracker));
  ev.value = 0;
  assert(is_activity_event(ev, tracker));

  // Button press and release count; key repeat (value=2) does not.
  ev.type = EV_KEY;
  ev.code = BTN_SOUTH;
  ev.value = 1;
  assert(is_activity_event(ev, tracker));
  assert(!is_guide_button_press(ev));
  ev.value = 2;
  assert(!is_activity_event(ev, tracker));
  ev.value = 0;
  assert(is_activity_event(ev, tracker));

  // Guide / Steam button press detection.
  ev.code = BTN_MODE;
  ev.value = 1;
  assert(is_guide_button_press(ev));
  ev.value = 0;
  assert(!is_guide_button_press(ev));
}

void test_debouncer_and_uevent_filter() {
  LaunchDebouncer debouncer(3000);
  assert(debouncer.allow(1000));
  assert(!debouncer.allow(2000));
  assert(!debouncer.allow(3999));
  assert(debouncer.allow(4000));
  assert(!debouncer.allow(5000));

  const char input_uevent[] = "add@/devices/pci/input\0ACTION=add\0SUBSYSTEM=input\0";
  assert(uevent_is_relevant(std::string_view(input_uevent, sizeof(input_uevent))));

  const char ps_uevent[] = "change@/devices/ps\0SUBSYSTEM=power_supply\0";
  assert(uevent_is_relevant(std::string_view(ps_uevent, sizeof(ps_uevent))));

  const char net_uevent[] = "add@/devices/virtual/net/veth0\0SUBSYSTEM=net\0";
  assert(!uevent_is_relevant(std::string_view(net_uevent, sizeof(net_uevent))));
}

void test_json_and_atomic_write() {
  ControllerState c1;
  c1.id = "event7";
  c1.name = "Valve \"Steam\"\nController\t\\2026";
  c1.vendor = hex_id(0x28de);
  c1.product = hex_id(0x1302);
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
  assert(json.find("\"version\":1") != std::string::npos);
  assert(json.find("\"pid\":4242") != std::string::npos);
  assert(json.find("\"active\":true") != std::string::npos);
  assert(json.find("Valve \\\"Steam\\\"\\nController\\t\\\\2026") != std::string::npos);
  assert(json.find("\"vendor\":\"28de\"") != std::string::npos);
  assert(json.find("\"battery\":87") != std::string::npos);
  assert(json.find("\"battery\":null") != std::string::npos);

  char tmpl[] = "/tmp/omarchy-gamepadd-test-XXXXXX";
  char* dir = mkdtemp(tmpl);
  assert(dir != nullptr);
  std::string state_file = std::string(dir) + "/sub/state.json";
  assert(write_file_atomic(state_file, json));
  assert(read_text(state_file) == json);

  unlink(state_file.c_str());
  rmdir((std::string(dir) + "/sub").c_str());
  rmdir(dir);
}

void test_steam_pid_and_battery_parsing() {
  assert(!parse_pid_string("").has_value());
  assert(!parse_pid_string("0").has_value());
  assert(!parse_pid_string("1").has_value());
  assert(!parse_pid_string("abc").has_value());
  assert(parse_pid_string(" 12345\n") == 12345);
  assert(is_steam_process_comm("steam\n"));
  assert(is_steam_process_comm("steamwebhelper"));
  assert(!is_steam_process_comm("steam-runtime"));

  // Synthetic home + proc tree to test Steam detection without touching host.
  char tmpl[] = "/tmp/omarchy-steam-test-XXXXXX";
  char* root = mkdtemp(tmpl);
  assert(root != nullptr);

  std::string base(root);
  assert(mkdir((base + "/home").c_str(), 0700) == 0);
  assert(mkdir((base + "/home/.steam").c_str(), 0700) == 0);
  assert(mkdir((base + "/proc").c_str(), 0700) == 0);
  assert(mkdir((base + "/proc/9999").c_str(), 0700) == 0);

  write_text(base + "/home/.steam/steam.pid", "9999\n");
  write_text(base + "/proc/9999/comm", "bash\n");
  assert(!is_steam_running(base + "/home", base + "/proc"));

  write_text(base + "/proc/9999/comm", "steam\n");
  assert(is_steam_running(base + "/home", base + "/proc"));

  // Synthetic sysfs tree to test controller battery reading.
  assert(mkdir((base + "/sys").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/devices").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/devices/hid0").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/devices/hid0/input0").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/devices/hid0/power_supply").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/devices/hid0/power_supply/steam-controller-battery").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/class").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/class/input").c_str(), 0700) == 0);
  assert(mkdir((base + "/sys/class/input/event42").c_str(), 0700) == 0);
  assert(symlink((base + "/sys/devices/hid0/input0").c_str(),
                 (base + "/sys/class/input/event42/device").c_str()) == 0);

  write_text(base + "/sys/devices/hid0/power_supply/steam-controller-battery/scope", "Device\n");
  write_text(base + "/sys/devices/hid0/power_supply/steam-controller-battery/capacity", "74\n");
  write_text(base + "/sys/devices/hid0/power_supply/steam-controller-battery/status", "Discharging\n");

  auto batt = read_controller_battery("event42", base + "/sys");
  assert(batt.has_value());
  assert(batt->capacity == 74);
  assert(batt->status == "Discharging");

  // Traversal attempt must be rejected.
  assert(!read_controller_battery("../event42", base + "/sys").has_value());

  // Clean up synthetic tree.
  std::string cmd = "rm -rf '" + base + "'";
  assert(std::system(cmd.c_str()) == 0);
}

}  // namespace

int main() {
  test_gamepad_classification();
  test_axis_deadzone_and_buttons();
  test_debouncer_and_uevent_filter();
  test_json_and_atomic_write();
  test_steam_pid_and_battery_parsing();
  std::printf("All omarchy-gamepadd tests passed.\n");
  return 0;
}
