#include "dial_engine.hpp"
#include "hid_led.hpp"
#include "layouts.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <linux/input.h>
#include <linux/uinput.h>
#include <poll.h>
#include <string>
#include <string_view>
#include <sys/ioctl.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/timerfd.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

namespace fs = std::filesystem;
using namespace asus_dialpad;

namespace {

uint64_t monotonic_us() {
  using namespace std::chrono;
  return duration_cast<microseconds>(steady_clock::now().time_since_epoch()).count();
}

std::string read_file_text(const fs::path& p) {
  std::ifstream f(p);
  if (!f) return {};
  return std::string((std::istreambuf_iterator<char>(f)),
                     std::istreambuf_iterator<char>());
}

struct DiscoveredDevice {
  std::string event_path;
  std::string hidraw_path;
  std::string hid_name;
  uint16_t vendor = 0;
  uint16_t product = 0;
  const DialLayout* layout = nullptr;
};

bool parse_hid_uevent(const std::string& text,
                      std::string& hid_name,
                      uint16_t& vendor,
                      uint16_t& product) {
  std::size_t pos = 0;
  bool got_id = false;
  while (pos < text.size()) {
    auto end = text.find('\n', pos);
    if (end == std::string::npos) end = text.size();
    std::string_view line(text.data() + pos, end - pos);
    pos = end + 1;
    if (line.rfind("HID_NAME=", 0) == 0) {
      hid_name = std::string(line.substr(9));
    } else if (line.rfind("HID_ID=", 0) == 0) {
      unsigned int bus = 0, vid = 0, pid = 0;
      std::string id_str(line.substr(7));
      if (std::sscanf(id_str.c_str(), "%x:%x:%x", &bus, &vid, &pid) == 3) {
        vendor = static_cast<uint16_t>(vid);
        product = static_cast<uint16_t>(pid);
        got_id = true;
      }
    }
  }
  return got_id;
}

std::optional<DiscoveredDevice> discover_dialpad_device() {
  const fs::path hid_root("/sys/bus/hid/devices");
  if (!fs::exists(hid_root)) return std::nullopt;

  for (const auto& entry : fs::directory_iterator(hid_root)) {
    std::string hid_name;
    uint16_t vid = 0, pid = 0;
    if (!parse_hid_uevent(read_file_text(entry.path() / "uevent"), hid_name, vid, pid)) {
      continue;
    }
    const DialLayout* layout = match_device_layout(hid_name, vid, pid);
    if (!layout) continue;

    // Locate hidraw child
    std::string hidraw_path;
    fs::path hidraw_dir = entry.path() / "hidraw";
    if (fs::exists(hidraw_dir)) {
      for (const auto& h : fs::directory_iterator(hidraw_dir)) {
        hidraw_path = "/dev/" + h.path().filename().string();
        break;
      }
    }

    // Locate Touchpad evdev child (the one with ABS_MT_SLOT / "Touchpad" in name)
    std::string event_path;
    fs::path input_dir = entry.path() / "input";
    if (fs::exists(input_dir)) {
      for (const auto& inp : fs::directory_iterator(input_dir)) {
        std::string iname = read_file_text(inp.path() / "name");
        bool is_touchpad = iname.find("Touchpad") != std::string::npos ||
                           iname.find("TouchPad") != std::string::npos;
        if (!is_touchpad) {
          // Also check capabilities/abs bit 47 (ABS_MT_SLOT) as fallback
          std::string abs_cap = read_file_text(inp.path() / "capabilities/abs");
          if (abs_cap.size() < 12) continue;
        }
        for (const auto& sub : fs::directory_iterator(inp.path())) {
          std::string fname = sub.path().filename().string();
          if (fname.rfind("event", 0) == 0) {
            event_path = "/dev/input/" + fname;
            break;
          }
        }
        if (!event_path.empty()) break;
      }
    }

    if (!event_path.empty()) {
      return DiscoveredDevice{event_path, hidraw_path, hid_name, vid, pid, layout};
    }
  }
  return std::nullopt;
}

bool test_bit(const uint8_t* bits, int bit) {
  return (bits[bit / 8] & (1u << (bit % 8))) != 0;
}

int create_virtual_touchpad(int src_fd, TouchpadCalibration& out_cal, int& out_slot_count) {
  int ufd = ::open("/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
  if (ufd < 0) {
    std::perror("open(/dev/uinput)");
    return -1;
  }

  uint8_t ev_bits[(EV_MAX + 7) / 8] = {};
  uint8_t key_bits[(KEY_MAX + 7) / 8] = {};
  uint8_t abs_bits[(ABS_MAX + 7) / 8] = {};
  uint8_t msc_bits[(MSC_MAX + 7) / 8] = {};
  uint8_t prop_bits[(INPUT_PROP_MAX + 7) / 8] = {};

  ::ioctl(src_fd, EVIOCGBIT(0, sizeof(ev_bits)), ev_bits);
  ::ioctl(src_fd, EVIOCGBIT(EV_KEY, sizeof(key_bits)), key_bits);
  ::ioctl(src_fd, EVIOCGBIT(EV_ABS, sizeof(abs_bits)), abs_bits);
  ::ioctl(src_fd, EVIOCGBIT(EV_MSC, sizeof(msc_bits)), msc_bits);
  ::ioctl(src_fd, EVIOCGPROP(sizeof(prop_bits)), prop_bits);

  ::ioctl(ufd, UI_SET_EVBIT, EV_SYN);
  if (test_bit(ev_bits, EV_KEY)) {
    ::ioctl(ufd, UI_SET_EVBIT, EV_KEY);
    for (int k = 0; k < KEY_MAX; ++k) {
      if (test_bit(key_bits, k)) {
        ::ioctl(ufd, UI_SET_KEYBIT, k);
      }
    }
  }
  if (test_bit(ev_bits, EV_MSC)) {
    ::ioctl(ufd, UI_SET_EVBIT, EV_MSC);
    for (int m = 0; m < MSC_MAX; ++m) {
      if (test_bit(msc_bits, m)) {
        ::ioctl(ufd, UI_SET_MSCBIT, m);
      }
    }
  }
  for (int p = 0; p < INPUT_PROP_MAX; ++p) {
    if (test_bit(prop_bits, p)) {
      ::ioctl(ufd, UI_SET_PROPBIT, p);
    }
  }

  out_slot_count = 5;
  if (test_bit(ev_bits, EV_ABS)) {
    ::ioctl(ufd, UI_SET_EVBIT, EV_ABS);
    for (int a = 0; a < ABS_MAX; ++a) {
      if (!test_bit(abs_bits, a)) continue;
      ::ioctl(ufd, UI_SET_ABSBIT, a);
      struct input_absinfo absinfo{};
      if (::ioctl(src_fd, EVIOCGABS(a), &absinfo) == 0) {
        struct uinput_abs_setup setup{};
        setup.code = static_cast<uint16_t>(a);
        setup.absinfo = absinfo;
        ::ioctl(ufd, UI_ABS_SETUP, &setup);

        if (a == ABS_MT_SLOT) {
          out_slot_count = std::clamp(absinfo.maximum - absinfo.minimum + 1, 1, kMaxSlots);
        } else if (a == ABS_MT_POSITION_X || (a == ABS_X && out_cal.max_x == 0)) {
          out_cal.min_x = absinfo.minimum;
          out_cal.max_x = absinfo.maximum;
          if (absinfo.resolution > 0) out_cal.res_x = absinfo.resolution;
        } else if (a == ABS_MT_POSITION_Y || (a == ABS_Y && out_cal.max_y == 0)) {
          out_cal.min_y = absinfo.minimum;
          out_cal.max_y = absinfo.maximum;
          if (absinfo.resolution > 0) out_cal.res_y = absinfo.resolution;
        }
      }
    }
  }

  struct uinput_setup usetup{};
  usetup.id.bustype = BUS_VIRTUAL;
  usetup.id.vendor = 0x0B05;
  usetup.id.product = 0x0221;
  usetup.id.version = 1;
  std::snprintf(usetup.name, sizeof(usetup.name), "ASUS DialPad Virtual Touchpad");

  if (::ioctl(ufd, UI_DEV_SETUP, &usetup) < 0 || ::ioctl(ufd, UI_DEV_CREATE) < 0) {
    std::perror("uinput virtual touchpad create");
    ::close(ufd);
    return -1;
  }
  return ufd;
}

// Scroll-only virtual wheel device: strictly REL_WHEEL / REL_HWHEEL (no keys)
int create_virtual_wheel() {
  int ufd = ::open("/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
  if (ufd < 0) return -1;

  ::ioctl(ufd, UI_SET_EVBIT, EV_SYN);
  ::ioctl(ufd, UI_SET_EVBIT, EV_REL);
  ::ioctl(ufd, UI_SET_RELBIT, REL_WHEEL);
  ::ioctl(ufd, UI_SET_RELBIT, REL_WHEEL_HI_RES);
  ::ioctl(ufd, UI_SET_RELBIT, REL_HWHEEL);
  ::ioctl(ufd, UI_SET_RELBIT, REL_HWHEEL_HI_RES);

  struct uinput_setup usetup{};
  usetup.id.bustype = BUS_VIRTUAL;
  usetup.id.vendor = 0x0B05;
  usetup.id.product = 0x0222;
  usetup.id.version = 1;
  std::snprintf(usetup.name, sizeof(usetup.name), "ASUS DialPad Virtual Wheel");

  if (::ioctl(ufd, UI_DEV_SETUP, &usetup) < 0 || ::ioctl(ufd, UI_DEV_CREATE) < 0) {
    ::close(ufd);
    return -1;
  }
  return ufd;
}

void write_ev(int fd, uint16_t type, uint16_t code, int32_t value) {
  struct input_event ev{};
  ev.type = type;
  ev.code = code;
  ev.value = value;
  ssize_t ignored = ::write(fd, &ev, sizeof(ev));
  (void)ignored;
}

void emit_scroll(int wheel_fd, int32_t v_hires, int32_t h_hires) {
  if (wheel_fd < 0) return;
  v_hires = std::clamp(v_hires, -1200, 1200);
  h_hires = std::clamp(h_hires, -1200, 1200);
  if (v_hires != 0) {
    write_ev(wheel_fd, EV_REL, REL_WHEEL_HI_RES, v_hires);
    if (v_hires / 120 != 0) write_ev(wheel_fd, EV_REL, REL_WHEEL, v_hires / 120);
  }
  if (h_hires != 0) {
    write_ev(wheel_fd, EV_REL, REL_HWHEEL_HI_RES, h_hires);
    if (h_hires / 120 != 0) write_ev(wheel_fd, EV_REL, REL_HWHEEL, h_hires / 120);
  }
  write_ev(wheel_fd, EV_SYN, SYN_REPORT, 0);
}

int create_unix_server(const std::string& path) {
  fs::path p(path);
  std::error_code ec;
  fs::create_directories(p.parent_path(), ec);
  ::unlink(path.c_str());

  int sfd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
  if (sfd < 0) return -1;

  struct sockaddr_un addr{};
  addr.sun_family = AF_UNIX;
  if (path.size() >= sizeof(addr.sun_path)) {
    ::close(sfd);
    return -1;
  }
  std::strncpy(addr.sun_path, path.c_str(), sizeof(addr.sun_path) - 1);

  if (::bind(sfd, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) < 0 ||
      ::listen(sfd, 8) < 0) {
    std::perror("unix socket bind/listen");
    ::close(sfd);
    return -1;
  }
  ::chmod(path.c_str(), 0666);
  return sfd;
}

std::string format_event_json(const DialEvent& ev) {
  char buf[128];
  switch (ev.type) {
    case DialEventType::Toggle:
      std::snprintf(buf, sizeof(buf), "{\"event\":\"toggle\",\"active\":%s}\n",
                    ev.value ? "true" : "false");
      break;
    case DialEventType::Rotate:
      std::snprintf(buf, sizeof(buf), "{\"event\":\"rotate\",\"steps\":%d}\n", ev.value);
      break;
    case DialEventType::Press:
      std::snprintf(buf, sizeof(buf), "{\"event\":\"press\"}\n");
      break;
    case DialEventType::Release:
      std::snprintf(buf, sizeof(buf), "{\"event\":\"release\"}\n");
      break;
    case DialEventType::LongPress:
      std::snprintf(buf, sizeof(buf), "{\"event\":\"long_press\"}\n");
      break;
  }
  return std::string(buf);
}

struct ClientConn {
  int fd = -1;
  std::string rx_buf;
};

void broadcast(std::vector<ClientConn>& clients, const std::string& msg) {
  for (auto it = clients.begin(); it != clients.end();) {
    ssize_t n = ::send(it->fd, msg.data(), msg.size(), MSG_NOSIGNAL);
    if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
      ::close(it->fd);
      it = clients.erase(it);
    } else {
      ++it;
    }
  }
}

// Parse simple integer field `"key":123` from a trusted small JSON command line.
bool parse_json_int(std::string_view line, std::string_view key, int32_t& out) {
  std::string needle = "\"" + std::string(key) + "\":";
  auto pos = line.find(needle);
  if (pos == std::string_view::npos) return false;
  pos += needle.size();
  while (pos < line.size() && line[pos] == ' ') ++pos;
  char* endp = nullptr;
  long val = std::strtol(std::string(line.substr(pos)).c_str(), &endp, 10);
  if (endp == nullptr) return false;
  out = static_cast<int32_t>(val);
  return true;
}

bool parse_json_bool(std::string_view line, std::string_view key, bool& out) {
  std::string needle = "\"" + std::string(key) + "\":";
  auto pos = line.find(needle);
  if (pos == std::string_view::npos) return false;
  pos += needle.size();
  while (pos < line.size() && line[pos] == ' ') ++pos;
  if (line.substr(pos, 4) == "true") {
    out = true;
    return true;
  }
  if (line.substr(pos, 5) == "false") {
    out = false;
    return true;
  }
  return false;
}

struct VirtualTouchpadEmitter {
  int fd = -1;
  int slot_count = 5;
  std::array<PassthroughSlot, kMaxSlots> prev_slots{};
  int prev_count = 0;
  bool prev_left = false;
  int current_slot = -1;

  void emit_frame(const FrameOutput& out, int32_t timestamp_msc, bool has_timestamp) {
    bool dirty = false;

    for (int i = 0; i < slot_count; ++i) {
      const auto& cur = out.pass_slots[i];
      const auto& old = prev_slots[i];
      bool changed = cur.tracking_id != old.tracking_id ||
                     (cur.tracking_id >= 0 &&
                      (cur.x != old.x || cur.y != old.y || cur.tool_type != old.tool_type));
      if (!changed) continue;
      dirty = true;
      if (current_slot != i) {
        write_ev(fd, EV_ABS, ABS_MT_SLOT, i);
        current_slot = i;
      }
      if (cur.tracking_id != old.tracking_id) {
        write_ev(fd, EV_ABS, ABS_MT_TRACKING_ID, cur.tracking_id);
      }
      if (cur.tracking_id >= 0) {
        if (cur.tracking_id != old.tracking_id || cur.x != old.x) {
          write_ev(fd, EV_ABS, ABS_MT_POSITION_X, cur.x);
        }
        if (cur.tracking_id != old.tracking_id || cur.y != old.y) {
          write_ev(fd, EV_ABS, ABS_MT_POSITION_Y, cur.y);
        }
        if (cur.tracking_id != old.tracking_id || cur.tool_type != old.tool_type) {
          write_ev(fd, EV_ABS, ABS_MT_TOOL_TYPE, cur.tool_type);
        }
      }
      prev_slots[i] = cur;
    }

    if (out.primary_pass_slot >= 0) {
      const auto& p = out.pass_slots[out.primary_pass_slot];
      write_ev(fd, EV_ABS, ABS_X, p.x);
      write_ev(fd, EV_ABS, ABS_Y, p.y);
      dirty = true;
    }

    if (out.active_pass_count != prev_count) {
      dirty = true;
      if ((out.active_pass_count > 0) != (prev_count > 0)) {
        write_ev(fd, EV_KEY, BTN_TOUCH, out.active_pass_count > 0 ? 1 : 0);
      }
      static constexpr uint16_t kToolKeys[5] = {
          BTN_TOOL_FINGER,
          BTN_TOOL_DOUBLETAP,
          BTN_TOOL_TRIPLETAP,
          BTN_TOOL_QUADTAP,
          BTN_TOOL_QUINTTAP,
      };
      int old_idx = std::min(prev_count, 5) - 1;
      int new_idx = std::min(out.active_pass_count, 5) - 1;
      if (old_idx != new_idx) {
        if (old_idx >= 0) write_ev(fd, EV_KEY, kToolKeys[old_idx], 0);
        if (new_idx >= 0) write_ev(fd, EV_KEY, kToolKeys[new_idx], 1);
      }
      prev_count = out.active_pass_count;
    }

    if (out.pass_left_btn != prev_left) {
      dirty = true;
      write_ev(fd, EV_KEY, BTN_LEFT, out.pass_left_btn ? 1 : 0);
      prev_left = out.pass_left_btn;
    }

    if (dirty) {
      if (has_timestamp) {
        write_ev(fd, EV_MSC, MSC_TIMESTAMP, timestamp_msc);
      }
      write_ev(fd, EV_SYN, SYN_REPORT, 0);
    }
  }
};

void arm_timerfd(int tfd, uint64_t deadline_us) {
  struct itimerspec its{};
  if (deadline_us > 0) {
    uint64_t now = monotonic_us();
    uint64_t delta_us = deadline_us > now ? (deadline_us - now) : 1000;
    its.it_value.tv_sec = static_cast<time_t>(delta_us / 1'000'000);
    its.it_value.tv_nsec = static_cast<long>((delta_us % 1'000'000) * 1000);
  }
  ::timerfd_settime(tfd, 0, &its, nullptr);
}

}  // namespace

int main(int argc, char** argv) {
  std::string event_override;
  std::string hidraw_override;
  std::string socket_path = "/run/asus-dialpad/events.sock";
  double step_deg = 20.0;
  int brightness = 1;

  for (int i = 1; i < argc; ++i) {
    std::string_view arg(argv[i]);
    if (arg == "--event-dev" && i + 1 < argc) {
      event_override = argv[++i];
    } else if (arg == "--hidraw-dev" && i + 1 < argc) {
      hidraw_override = argv[++i];
    } else if (arg == "--socket-path" && i + 1 < argc) {
      socket_path = argv[++i];
    } else if (arg == "--step-deg" && i + 1 < argc) {
      step_deg = std::strtod(argv[++i], nullptr);
    } else if (arg == "--brightness" && i + 1 < argc) {
      brightness = std::clamp(std::atoi(argv[++i]), 0, 15);
    } else if (arg == "--help" || arg == "-h") {
      std::cout << "Usage: asus-dialpad-daemon [--event-dev /dev/input/eventX] "
                   "[--hidraw-dev /dev/hidrawX] [--socket-path PATH] "
                   "[--step-deg DEG] [--brightness 0..15]\n";
      return 0;
    }
  }

  auto discovered = discover_dialpad_device();
  if (!discovered && event_override.empty()) {
    std::cerr << "asus-dialpad-daemon: no supported ASUS DialPad touchpad found\n";
    return 1;
  }

  std::string event_path = !event_override.empty() ? event_override : discovered->event_path;
  std::string hidraw_path = !hidraw_override.empty() ? hidraw_override : (discovered ? discovered->hidraw_path : "");
  DialLayout layout = discovered ? *discovered->layout : kLayoutH75;
  layout.step_degrees = std::clamp(step_deg, 4.0, 90.0);

  std::cerr << "asus-dialpad-daemon: using event=" << event_path
            << " hidraw=" << (hidraw_path.empty() ? "<none>" : hidraw_path)
            << " layout=" << layout.name << "\n";

  int ev_fd = ::open(event_path.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC);
  if (ev_fd < 0) {
    std::perror(("open(" + event_path + ")").c_str());
    return 1;
  }

  TouchpadCalibration cal{};
  int slot_count = 5;
  int utp_fd = create_virtual_touchpad(ev_fd, cal, slot_count);
  if (utp_fd < 0) {
    ::close(ev_fd);
    return 1;
  }
  int wheel_fd = create_virtual_wheel();

  if (::ioctl(ev_fd, EVIOCGRAB, 1) < 0) {
    std::perror("EVIOCGRAB");
    ::ioctl(utp_fd, UI_DEV_DESTROY);
    ::close(utp_fd);
    if (wheel_fd >= 0) {
      ::ioctl(wheel_fd, UI_DEV_DESTROY);
      ::close(wheel_fd);
    }
    ::close(ev_fd);
    return 1;
  }

  int srv_fd = create_unix_server(socket_path);
  if (srv_fd < 0) {
    std::cerr << "asus-dialpad-daemon: failed to create socket " << socket_path << "\n";
  }

  HidLedController led(hidraw_path);
  if (!hidraw_path.empty()) {
    led.open();
    led.set_brightness(static_cast<uint8_t>(brightness));
    led.set_on(false);
  }

  sigset_t sigmask;
  sigemptyset(&sigmask);
  sigaddset(&sigmask, SIGINT);
  sigaddset(&sigmask, SIGTERM);
  sigprocmask(SIG_BLOCK, &sigmask, nullptr);
  int sig_fd = ::signalfd(-1, &sigmask, SFD_NONBLOCK | SFD_CLOEXEC);
  int timer_fd = ::timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);

  DialEngine engine(layout, cal);
  VirtualTouchpadEmitter emitter;
  emitter.fd = utp_fd;
  emitter.slot_count = slot_count;

  std::array<RawSlotState, kMaxSlots> raw_slots{};
  int cur_slot = 0;
  bool phys_left = false;
  int32_t last_msc_ts = 0;
  bool has_msc_ts = false;
  std::vector<ClientConn> clients;

  auto handle_dial_events = [&](const std::vector<DialEvent>& events) {
    for (const auto& ev : events) {
      if (ev.type == DialEventType::Toggle) {
        if (led.is_open()) {
          led.set_on(ev.value != 0);
          if (ev.value != 0) {
            led.set_brightness(static_cast<uint8_t>(brightness));
          }
        }
      }
      broadcast(clients, format_event_json(ev));
    }
  };

  bool running = true;
  while (running) {
    std::vector<struct pollfd> pfds;
    pfds.push_back({ev_fd, POLLIN, 0});
    pfds.push_back({sig_fd, POLLIN, 0});
    pfds.push_back({timer_fd, POLLIN, 0});
    if (srv_fd >= 0) pfds.push_back({srv_fd, POLLIN, 0});
    std::size_t client_offset = pfds.size();
    for (const auto& c : clients) {
      pfds.push_back({c.fd, POLLIN, 0});
    }

    int rc = ::poll(pfds.data(), pfds.size(), -1);
    if (rc < 0) {
      if (errno == EINTR) continue;
      break;
    }

    // Signal check
    if (pfds[1].revents & POLLIN) {
      struct signalfd_siginfo si{};
      ssize_t ignored = ::read(sig_fd, &si, sizeof(si));
      (void)ignored;
      running = false;
      break;
    }

    // Timer check (long-press firing)
    if (pfds[2].revents & POLLIN) {
      uint64_t expirations = 0;
      ssize_t ignored = ::read(timer_fd, &expirations, sizeof(expirations));
      (void)ignored;
      auto evs = engine.poll_timers(monotonic_us());
      handle_dial_events(evs);
      arm_timerfd(timer_fd, engine.next_timer_us());
    }

    // Touchpad evdev input
    if (pfds[0].revents & (POLLERR | POLLHUP)) {
      std::cerr << "asus-dialpad-daemon: touchpad device disconnected\n";
      running = false;
      break;
    }
    if (pfds[0].revents & POLLIN) {
      struct input_event evs[64];
      while (true) {
        ssize_t n = ::read(ev_fd, evs, sizeof(evs));
        if (n <= 0) break;
        std::size_t count = static_cast<std::size_t>(n) / sizeof(struct input_event);
        for (std::size_t i = 0; i < count; ++i) {
          const auto& e = evs[i];
          if (e.type == EV_ABS) {
            if (e.code == ABS_MT_SLOT) {
              cur_slot = std::clamp(e.value, 0, kMaxSlots - 1);
            } else if (e.code == ABS_MT_TRACKING_ID) {
              raw_slots[cur_slot].tracking_id = e.value;
            } else if (e.code == ABS_MT_POSITION_X) {
              raw_slots[cur_slot].x = e.value;
            } else if (e.code == ABS_MT_POSITION_Y) {
              raw_slots[cur_slot].y = e.value;
            } else if (e.code == ABS_MT_TOOL_TYPE) {
              raw_slots[cur_slot].tool_type = e.value;
            }
          } else if (e.type == EV_KEY && e.code == BTN_LEFT) {
            phys_left = (e.value != 0);
          } else if (e.type == EV_MSC && e.code == MSC_TIMESTAMP) {
            last_msc_ts = e.value;
            has_msc_ts = true;
          } else if (e.type == EV_SYN && e.code == SYN_REPORT) {
            auto out = engine.process_frame(monotonic_us(), raw_slots, slot_count, phys_left);
            emitter.emit_frame(out, last_msc_ts, has_msc_ts);
            has_msc_ts = false;
            if (!out.dial_events.empty()) {
              handle_dial_events(out.dial_events);
            }
            arm_timerfd(timer_fd, engine.next_timer_us());
          }
        }
      }
    }

    // Accept new Unix socket clients
    if (srv_fd >= 0 && (pfds[3].revents & POLLIN)) {
      while (true) {
        int cfd = ::accept4(srv_fd, nullptr, nullptr, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (cfd < 0) break;
        clients.push_back({cfd, {}});
        char hello[160];
        std::snprintf(hello, sizeof(hello),
                      "{\"event\":\"state\",\"active\":%s,\"brightness\":%d,\"layout\":\"%s\"}\n",
                      engine.is_active() ? "true" : "false", brightness, layout.name);
        (void)::send(cfd, hello, std::strlen(hello), MSG_NOSIGNAL);
      }
    }

    // Handle bounded client commands (set_active, set_brightness, scroll, get_state)
    for (std::size_t idx = clients.size(); idx-- > 0;) {
      if (client_offset + idx >= pfds.size()) continue;
      short rev = pfds[client_offset + idx].revents;
      if (rev & (POLLHUP | POLLERR)) {
        ::close(clients[idx].fd);
        clients.erase(clients.begin() + static_cast<std::ptrdiff_t>(idx));
        continue;
      }
      if (rev & POLLIN) {
        char buf[512];
        ssize_t n = ::read(clients[idx].fd, buf, sizeof(buf));
        if (n <= 0) {
          ::close(clients[idx].fd);
          clients.erase(clients.begin() + static_cast<std::ptrdiff_t>(idx));
          continue;
        }
        clients[idx].rx_buf.append(buf, static_cast<std::size_t>(n));
        if (clients[idx].rx_buf.size() > 4096) {
          clients[idx].rx_buf.clear();
          continue;
        }
        while (true) {
          auto nl = clients[idx].rx_buf.find('\n');
          if (nl == std::string::npos) break;
          std::string line = clients[idx].rx_buf.substr(0, nl);
          clients[idx].rx_buf.erase(0, nl + 1);

          if (line.find("\"cmd\":\"set_active\"") != std::string::npos) {
            bool on = false;
            if (parse_json_bool(line, "active", on)) {
              engine.set_active(on);
              if (led.is_open()) {
                led.set_on(on);
                if (on) led.set_brightness(static_cast<uint8_t>(brightness));
              }
              broadcast(clients, format_event_json({DialEventType::Toggle, on ? 1 : 0}));
            }
          } else if (line.find("\"cmd\":\"set_brightness\"") != std::string::npos) {
            int32_t lvl = 1;
            if (parse_json_int(line, "level", lvl)) {
              brightness = std::clamp(lvl, 0, 15);
              if (led.is_open()) led.set_brightness(static_cast<uint8_t>(brightness));
            }
          } else if (line.find("\"cmd\":\"scroll\"") != std::string::npos) {
            int32_t v = 0, h = 0;
            parse_json_int(line, "v", v);
            parse_json_int(line, "h", h);
            emit_scroll(wheel_fd, v, h);
          } else if (line.find("\"cmd\":\"get_state\"") != std::string::npos) {
            char st[160];
            std::snprintf(st, sizeof(st),
                          "{\"event\":\"state\",\"active\":%s,\"brightness\":%d,\"layout\":\"%s\"}\n",
                          engine.is_active() ? "true" : "false", brightness, layout.name);
            (void)::send(clients[idx].fd, st, std::strlen(st), MSG_NOSIGNAL);
          }
        }
      }
    }
  }

  // Graceful shutdown: LED off, ungrab touchpad, destroy virtual devices
  if (led.is_open()) {
    led.set_on(false);
    led.close();
  }
  for (auto& c : clients) ::close(c.fd);
  if (srv_fd >= 0) {
    ::close(srv_fd);
    ::unlink(socket_path.c_str());
  }
  if (timer_fd >= 0) ::close(timer_fd);
  if (sig_fd >= 0) ::close(sig_fd);
  ::ioctl(ev_fd, EVIOCGRAB, 0);
  ::close(ev_fd);
  ::ioctl(utp_fd, UI_DEV_DESTROY);
  ::close(utp_fd);
  if (wheel_fd >= 0) {
    ::ioctl(wheel_fd, UI_DEV_DESTROY);
    ::close(wheel_fd);
  }
  return 0;
}
