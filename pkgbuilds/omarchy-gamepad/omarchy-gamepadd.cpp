#include "omarchy-gamepadd.hpp"

#include <dirent.h>
#include <fcntl.h>
#include <linux/netlink.h>
#include <signal.h>
#include <sys/epoll.h>
#include <sys/ioctl.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/timerfd.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <climits>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <map>
#include <string>
#include <vector>

namespace omarchy::gamepad {

namespace {

constexpr size_t kBitsPerLong = sizeof(unsigned long) * 8;
constexpr size_t words_for(unsigned int max_code) {
  return (max_code / kBitsPerLong) + 1;
}

std::string trim_copy(std::string_view sv) {
  size_t start = 0;
  while (start < sv.size() &&
         (sv[start] == ' ' || sv[start] == '\t' || sv[start] == '\n' ||
          sv[start] == '\r')) {
    ++start;
  }
  size_t end = sv.size();
  while (end > start &&
         (sv[end - 1] == ' ' || sv[end - 1] == '\t' || sv[end - 1] == '\n' ||
          sv[end - 1] == '\r')) {
    --end;
  }
  return std::string(sv.substr(start, end - start));
}

std::optional<std::string> read_small_file(const std::string& path,
                                           size_t max_bytes = 256) {
  UniqueFd fd(open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK));
  if (!fd.valid()) return std::nullopt;

  std::string out;
  out.resize(max_bytes);
  ssize_t n = read(fd.get(), out.data(), max_bytes);
  if (n < 0) return std::nullopt;
  out.resize(static_cast<size_t>(n));
  return out;
}

bool is_hat_axis(uint16_t code) noexcept {
  return code >= ABS_HAT0X && code <= ABS_HAT3Y;
}

bool is_numeric_name(const char* name) noexcept {
  if (!name || *name == '\0') return false;
  for (const char* p = name; *p != '\0'; ++p) {
    if (*p < '0' || *p > '9') return false;
  }
  return true;
}

bool is_ignored_power_supply(std::string_view name) noexcept {
  return name.starts_with("BAT") || name.starts_with("AC") ||
         name.starts_with("ADP") || name.starts_with("ucsi") ||
         name.starts_with("macsmc");
}

#ifndef OMARCHY_GAMEPADD_TESTING
int64_t monotonic_ms() noexcept {
  struct timespec ts {};
  if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
  return static_cast<int64_t>(ts.tv_sec) * 1000 +
         static_cast<int64_t>(ts.tv_nsec) / 1000000;
}
#endif

bool ensure_parent_dir(std::string_view path) {
  auto slash = path.rfind('/');
  if (slash == std::string_view::npos || slash == 0) return true;
  std::string dir(path.substr(0, slash));
  if (mkdir(dir.c_str(), 0700) == 0 || errno == EEXIST) return true;
  return false;
}

#ifndef OMARCHY_GAMEPADD_TESTING
bool has_executable_in_path(std::string_view binary) {
  if (binary.empty()) return false;
  if (binary.find('/') != std::string_view::npos) {
    return access(std::string(binary).c_str(), X_OK) == 0;
  }
  const char* path_env = std::getenv("PATH");
  if (!path_env) return false;
  std::string_view path_sv(path_env);
  size_t pos = 0;
  while (pos <= path_sv.size()) {
    size_t next = path_sv.find(':', pos);
    std::string_view dir = (next == std::string_view::npos)
                               ? path_sv.substr(pos)
                               : path_sv.substr(pos, next - pos);
    if (!dir.empty()) {
      std::string full;
      full.reserve(dir.size() + 1 + binary.size());
      full.append(dir);
      full.push_back('/');
      full.append(binary);
      if (access(full.c_str(), X_OK) == 0) return true;
    }
    if (next == std::string_view::npos) break;
    pos = next + 1;
  }
  return false;
}

void launch_steam_bigpicture() {
  if (!has_executable_in_path("steam")) return;

  const bool use_uwsm = has_executable_in_path("uwsm-app");
  pid_t pid = fork();
  if (pid != 0) return;

  // Child: detach into a new session and close stdio.
  (void)setsid();
  int devnull = open("/dev/null", O_RDWR);
  if (devnull >= 0) {
    (void)dup2(devnull, STDIN_FILENO);
    (void)dup2(devnull, STDOUT_FILENO);
    (void)dup2(devnull, STDERR_FILENO);
    if (devnull > STDERR_FILENO) close(devnull);
  }

  if (use_uwsm) {
    char arg0[] = "uwsm-app";
    char arg1[] = "--";
    char arg2[] = "steam";
    char arg3[] = "-bigpicture";
    char* const argv[] = {arg0, arg1, arg2, arg3, nullptr};
    execvp(arg0, argv);
  }

  char arg0[] = "steam";
  char arg1[] = "-bigpicture";
  char* const argv[] = {arg0, arg1, nullptr};
  execvp(arg0, argv);
  _exit(127);
}
#endif

}  // namespace

UniqueFd::~UniqueFd() noexcept { reset(); }

UniqueFd::UniqueFd(UniqueFd&& other) noexcept : fd_(other.fd_) {
  other.fd_ = -1;
}

UniqueFd& UniqueFd::operator=(UniqueFd&& other) noexcept {
  if (this != &other) {
    reset(other.fd_);
    other.fd_ = -1;
  }
  return *this;
}

void UniqueFd::reset(int fd) noexcept {
  if (fd_ >= 0) {
    close(fd_);
  }
  fd_ = fd;
}

bool test_bit(std::span<const unsigned long> bits, unsigned int bit) noexcept {
  const size_t word = bit / kBitsPerLong;
  if (word >= bits.size()) return false;
  return (bits[word] & (1UL << (bit % kBitsPerLong))) != 0;
}

bool is_gamepad_caps(std::span<const unsigned long> ev_bits,
                     std::span<const unsigned long> key_bits,
                     std::span<const unsigned long> abs_bits,
                     std::span<const unsigned long> prop_bits) noexcept {
  // Never treat standalone IMU / motion sensor nodes as gamepads.
  if (test_bit(prop_bits, INPUT_PROP_ACCELEROMETER)) return false;

  if (!test_bit(ev_bits, EV_KEY)) return false;

  const bool has_gamepad_btn =
      test_bit(key_bits, BTN_GAMEPAD) || test_bit(key_bits, BTN_SOUTH) ||
      test_bit(key_bits, BTN_TRIGGER) || test_bit(key_bits, BTN_THUMB);
  if (has_gamepad_btn) return true;

  // Fallback for controllers that expose BTN_MODE alongside gamepad axes
  // (excluding mice/touchpads which expose BTN_LEFT).
  if (test_bit(key_bits, BTN_LEFT)) return false;
  if (test_bit(key_bits, BTN_MODE) && test_bit(ev_bits, EV_ABS) &&
      (test_bit(abs_bits, ABS_X) || test_bit(abs_bits, ABS_Y) ||
       test_bit(abs_bits, ABS_HAT0X))) {
    return true;
  }

  return false;
}

void AxisTracker::set_range(uint16_t code, AxisRange range) {
  ranges_[code] = range;
}

bool AxisTracker::on_abs_event(uint16_t code, int32_t value) {
  auto& st = states_[code];
  if (is_hat_axis(code)) {
    if (!st.initialized) {
      st.initialized = true;
      st.baseline = value;
      st.last_value = value;
      return value != 0;
    }
    if (value != st.last_value) {
      st.last_value = value;
      return true;
    }
    return false;
  }

  if (!st.initialized) {
    st.initialized = true;
    st.baseline = value;
    st.last_value = value;
    return false;
  }

  int64_t threshold = 1024;
  if (auto it = ranges_.find(code); it != ranges_.end()) {
    const int64_t span = static_cast<int64_t>(it->second.maximum) -
                         static_cast<int64_t>(it->second.minimum);
    const int64_t pct_threshold = span > 0 ? std::max<int64_t>(1, span / 5) : 1024;
    const int64_t flat_threshold =
        it->second.flat > 0 ? static_cast<int64_t>(it->second.flat) * 2 : 0;
    threshold = std::max(pct_threshold, flat_threshold);
  }

  const int64_t delta_from_rest =
      std::llabs(static_cast<int64_t>(value) - static_cast<int64_t>(st.baseline));
  const int64_t delta_from_last =
      std::llabs(static_cast<int64_t>(value) - static_cast<int64_t>(st.last_value));

  if (delta_from_rest >= threshold && delta_from_last >= std::max<int64_t>(1, threshold / 4)) {
    st.last_value = value;
    return true;
  }

  if (delta_from_rest < threshold / 2) {
    st.last_value = value;
  }
  return false;
}

void AxisTracker::clear() {
  ranges_.clear();
  states_.clear();
}

bool LaunchDebouncer::allow(int64_t now_ms) noexcept {
  if (last_launch_ms_ >= 0 && (now_ms - last_launch_ms_) < cooldown_ms_) {
    return false;
  }
  last_launch_ms_ = now_ms;
  return true;
}

bool is_activity_event(const struct input_event& ev, AxisTracker& tracker) {
  if (ev.type == EV_KEY) {
    return ev.value == 0 || ev.value == 1;
  }
  if (ev.type == EV_ABS) {
    return tracker.on_abs_event(ev.code, ev.value);
  }
  return false;
}

bool is_guide_button_press(const struct input_event& ev) noexcept {
  return ev.type == EV_KEY && ev.code == BTN_MODE && ev.value == 1;
}

bool uevent_is_relevant(std::string_view payload) noexcept {
  size_t pos = 0;
  while (pos < payload.size()) {
    size_t end = payload.find('\0', pos);
    if (end == std::string_view::npos) end = payload.size();
    std::string_view line = payload.substr(pos, end - pos);
    if (line == "SUBSYSTEM=input" || line == "SUBSYSTEM=power_supply") {
      return true;
    }
    pos = end + 1;
  }
  return false;
}

std::string transport_name(uint16_t bustype) {
  switch (bustype) {
    case BUS_USB:
      return "usb";
    case BUS_BLUETOOTH:
      return "bluetooth";
    default:
      return "other";
  }
}

std::string hex_id(uint16_t value) {
  char buf[8];
  std::snprintf(buf, sizeof(buf), "%04x", static_cast<unsigned>(value));
  return std::string(buf);
}

std::string json_escape(std::string_view input) {
  std::string out;
  out.reserve(input.size() + 8);
  for (unsigned char c : input) {
    switch (c) {
      case '"':
        out += "\\\"";
        break;
      case '\\':
        out += "\\\\";
        break;
      case '\b':
        out += "\\b";
        break;
      case '\f':
        out += "\\f";
        break;
      case '\n':
        out += "\\n";
        break;
      case '\r':
        out += "\\r";
        break;
      case '\t':
        out += "\\t";
        break;
      default:
        if (c < 0x20) {
          char esc[8];
          std::snprintf(esc, sizeof(esc), "\\u%04x", static_cast<unsigned>(c));
          out += esc;
        } else {
          out.push_back(static_cast<char>(c));
        }
        break;
    }
  }
  return out;
}

std::string serialize_state_json(
    pid_t pid,
    bool active,
    const std::vector<ControllerState>& controllers) {
  std::string out;
  out.reserve(128 + controllers.size() * 140);
  out += "{\"version\":1,\"pid\":";
  out += std::to_string(static_cast<long long>(pid));
  out += ",\"active\":";
  out += active ? "true" : "false";
  out += ",\"controllers\":[";

  for (size_t i = 0; i < controllers.size(); ++i) {
    const auto& c = controllers[i];
    if (i > 0) out.push_back(',');
    out += "{\"id\":\"";
    out += json_escape(c.id);
    out += "\",\"name\":\"";
    out += json_escape(c.name);
    out += "\",\"vendor\":\"";
    out += json_escape(c.vendor);
    out += "\",\"product\":\"";
    out += json_escape(c.product);
    out += "\",\"transport\":\"";
    out += json_escape(c.transport);
    out += "\",\"battery\":";
    if (c.battery.has_value()) {
      out += std::to_string(*c.battery);
    } else {
      out += "null";
    }
    out += ",\"batteryStatus\":\"";
    out += json_escape(c.battery_status);
    out += "\"}";
  }

  out += "]}\n";
  return out;
}

std::optional<pid_t> parse_pid_string(std::string_view content) noexcept {
  std::string trimmed = trim_copy(content);
  if (trimmed.empty()) return std::nullopt;
  char* end = nullptr;
  errno = 0;
  long val = std::strtol(trimmed.c_str(), &end, 10);
  if (errno != 0 || end == trimmed.c_str() || *end != '\0') return std::nullopt;
  if (val <= 1 || val > std::numeric_limits<pid_t>::max()) return std::nullopt;
  return static_cast<pid_t>(val);
}

bool is_steam_process_comm(std::string_view comm) noexcept {
  std::string trimmed = trim_copy(comm);
  return trimmed == "steam" || trimmed == "steamwebhelper";
}

bool is_steam_running(std::string_view home_dir, std::string_view proc_root) {
  const uid_t my_uid = getuid();

  if (!home_dir.empty()) {
    std::string pid_path(home_dir);
    pid_path += "/.steam/steam.pid";
    if (auto content = read_small_file(pid_path, 32)) {
      if (auto pid = parse_pid_string(*content)) {
        std::string comm_path(proc_root);
        comm_path += "/";
        comm_path += std::to_string(static_cast<long long>(*pid));
        comm_path += "/comm";
        if (auto comm = read_small_file(comm_path, 64)) {
          if (is_steam_process_comm(*comm)) return true;
        }
      }
    }
  }

  DIR* dir = opendir(std::string(proc_root).c_str());
  if (!dir) return false;

  bool found = false;
  while (struct dirent* ent = readdir(dir)) {
    if (!is_numeric_name(ent->d_name)) continue;

    std::string entry_dir(proc_root);
    entry_dir.push_back('/');
    entry_dir += ent->d_name;

    struct stat st {};
    if (stat(entry_dir.c_str(), &st) != 0 || st.st_uid != my_uid) continue;

    std::string comm_path = entry_dir + "/comm";
    if (auto comm = read_small_file(comm_path, 64)) {
      if (is_steam_process_comm(*comm)) {
        found = true;
        break;
      }
    }
  }
  closedir(dir);
  return found;
}

std::optional<BatteryInfo> read_controller_battery(
    std::string_view event_name, std::string_view sys_root) {
  if (event_name.empty() || event_name.find('/') != std::string_view::npos) {
    return std::nullopt;
  }

  std::string dev_link(sys_root);
  dev_link += "/class/input/";
  dev_link += event_name;
  dev_link += "/device";

  char resolved[PATH_MAX];
  std::string cur = realpath(dev_link.c_str(), resolved) ? std::string(resolved)
                                                         : dev_link;

  for (int depth = 0; depth < 4 && !cur.empty(); ++depth) {
    std::string ps_dir = cur + "/power_supply";
    DIR* dir = opendir(ps_dir.c_str());
    if (dir) {
      while (struct dirent* ent = readdir(dir)) {
        std::string_view name(ent->d_name);
        if (name == "." || name == ".." || is_ignored_power_supply(name)) {
          continue;
        }
        std::string item = ps_dir + "/" + ent->d_name;

        if (auto scope = read_small_file(item + "/scope", 32)) {
          if (trim_copy(*scope) != "Device") continue;
        } else {
          // Without an explicit scope file, only accept batteries under a
          // USB, HID, Bluetooth, or input device hierarchy.
          if (cur.find("/usb") == std::string::npos &&
              cur.find("/hid") == std::string::npos &&
              cur.find("/bluetooth") == std::string::npos &&
              cur.find("/input") == std::string::npos) {
            continue;
          }
        }

        auto cap_raw = read_small_file(item + "/capacity", 32);
        if (!cap_raw) continue;
        std::string cap_str = trim_copy(*cap_raw);
        if (cap_str.empty()) continue;

        char* end = nullptr;
        errno = 0;
        long cap = std::strtol(cap_str.c_str(), &end, 10);
        if (errno != 0 || end == cap_str.c_str() || *end != '\0') continue;

        BatteryInfo info;
        info.capacity = static_cast<int>(std::clamp<long>(cap, 0, 100));
        if (auto status_raw = read_small_file(item + "/status", 32)) {
          info.status = trim_copy(*status_raw);
        }
        closedir(dir);
        return info;
      }
      closedir(dir);
    }

    auto slash = cur.rfind('/');
    if (slash == std::string::npos || slash == 0) break;
    cur.resize(slash);
  }

  return std::nullopt;
}

bool write_file_atomic(std::string_view path, std::string_view content) {
  if (path.empty() || !ensure_parent_dir(path)) return false;

  std::string tmp_path(path);
  tmp_path += ".tmp.";
  tmp_path += std::to_string(static_cast<long long>(getpid()));

  UniqueFd fd(open(tmp_path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC,
                   0600));
  if (!fd.valid()) return false;

  size_t written = 0;
  while (written < content.size()) {
    ssize_t n = write(fd.get(), content.data() + written,
                      content.size() - written);
    if (n < 0) {
      if (errno == EINTR) continue;
      fd.reset();
      unlink(tmp_path.c_str());
      return false;
    }
    written += static_cast<size_t>(n);
  }

  fd.reset();
  if (rename(tmp_path.c_str(), std::string(path).c_str()) != 0) {
    unlink(tmp_path.c_str());
    return false;
  }
  return true;
}

#ifndef OMARCHY_GAMEPADD_TESTING

namespace {

struct OpenDevice {
  UniqueFd fd;
  ControllerState state;
  AxisTracker tracker;
};

bool probe_gamepad(const std::string& event_name, OpenDevice& out) {
  std::string dev_path = "/dev/input/" + event_name;
  UniqueFd fd(open(dev_path.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC));
  if (!fd.valid()) return false;

  std::array<unsigned long, words_for(EV_MAX)> ev_bits {};
  std::array<unsigned long, words_for(KEY_MAX)> key_bits {};
  std::array<unsigned long, words_for(ABS_MAX)> abs_bits {};
  std::array<unsigned long, words_for(INPUT_PROP_MAX)> prop_bits {};

  if (ioctl(fd.get(), EVIOCGBIT(0, sizeof(ev_bits)), ev_bits.data()) < 0) {
    return false;
  }
  if (test_bit(ev_bits, EV_KEY)) {
    (void)ioctl(fd.get(), EVIOCGBIT(EV_KEY, sizeof(key_bits)), key_bits.data());
  }
  if (test_bit(ev_bits, EV_ABS)) {
    (void)ioctl(fd.get(), EVIOCGBIT(EV_ABS, sizeof(abs_bits)), abs_bits.data());
  }
  (void)ioctl(fd.get(), EVIOCGPROP(sizeof(prop_bits)), prop_bits.data());

  if (!is_gamepad_caps(ev_bits, key_bits, abs_bits, prop_bits)) {
    return false;
  }

  struct input_id id {};
  (void)ioctl(fd.get(), EVIOCGID, &id);

  char name_buf[128] = {};
  if (ioctl(fd.get(), EVIOCGNAME(sizeof(name_buf) - 1), name_buf) < 0 ||
      name_buf[0] == '\0') {
    std::snprintf(name_buf, sizeof(name_buf), "Gamepad");
  }

  out.tracker.clear();
  if (test_bit(ev_bits, EV_ABS)) {
    for (uint16_t code = 0; code <= ABS_MAX; ++code) {
      if (!test_bit(abs_bits, code)) continue;
      struct input_absinfo info {};
      if (ioctl(fd.get(), EVIOCGABS(code), &info) == 0) {
        out.tracker.set_range(code, AxisRange{info.minimum, info.maximum, info.flat});
      }
    }
  }

  out.state.id = event_name;
  out.state.name = trim_copy(name_buf);
  out.state.vendor = hex_id(id.vendor);
  out.state.product = hex_id(id.product);
  out.state.transport = transport_name(id.bustype);
  if (auto batt = read_controller_battery(event_name)) {
    out.state.battery = batt->capacity;
    out.state.battery_status = batt->status;
  } else {
    out.state.battery = std::nullopt;
    out.state.battery_status.clear();
  }

  out.fd = std::move(fd);
  return true;
}

void arm_timer_ms(int tfd, int64_t ms) noexcept {
  struct itimerspec its {};
  if (ms > 0) {
    its.it_value.tv_sec = ms / 1000;
    its.it_value.tv_nsec = (ms % 1000) * 1000000L;
  }
  (void)timerfd_settime(tfd, 0, &its, nullptr);
}

void drain_timer(int tfd) noexcept {
  uint64_t expirations = 0;
  while (read(tfd, &expirations, sizeof(expirations)) > 0) {
  }
}

class Daemon {
 public:
  Daemon(std::string state_path, int grace_seconds)
      : state_path_(std::move(state_path)),
        grace_ms_(static_cast<int64_t>(grace_seconds) * 1000) {
    const char* home = std::getenv("HOME");
    if (home) home_dir_ = home;
  }

  int run() {
    signal(SIGPIPE, SIG_IGN);
    signal(SIGCHLD, SIG_IGN);

    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGTERM);
    sigaddset(&mask, SIGINT);
    sigaddset(&mask, SIGHUP);
    if (sigprocmask(SIG_BLOCK, &mask, nullptr) < 0) return 1;

    sig_fd_.reset(signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC));
    epoll_fd_.reset(epoll_create1(EPOLL_CLOEXEC));
    grace_timer_fd_.reset(
        timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC));
    rescan_timer_fd_.reset(
        timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC));

    if (!sig_fd_.valid() || !epoll_fd_.valid() || !grace_timer_fd_.valid() ||
        !rescan_timer_fd_.valid()) {
      return 1;
    }

    netlink_fd_.reset(open_netlink());
    if (!add_epoll(sig_fd_.get()) || !add_epoll(grace_timer_fd_.get()) ||
        !add_epoll(rescan_timer_fd_.get())) {
      return 1;
    }
    if (netlink_fd_.valid()) {
      (void)add_epoll(netlink_fd_.get());
    }

    rescan_devices();
    publish_state(true);

    std::array<struct epoll_event, 32> events {};
    bool running = true;
    while (running) {
      int n = epoll_wait(epoll_fd_.get(), events.data(),
                         static_cast<int>(events.size()), -1);
      if (n < 0) {
        if (errno == EINTR) continue;
        break;
      }

      for (int i = 0; i < n; ++i) {
        const int fd = events[i].data.fd;
        if (fd == sig_fd_.get()) {
          running = false;
          break;
        }
        if (fd == netlink_fd_.get()) {
          handle_netlink();
        } else if (fd == rescan_timer_fd_.get()) {
          drain_timer(rescan_timer_fd_.get());
          rescan_devices();
          publish_state(false);
        } else if (fd == grace_timer_fd_.get()) {
          drain_timer(grace_timer_fd_.get());
          if (active_) {
            active_ = false;
            publish_state(false);
          }
        } else {
          handle_input_fd(fd, events[i].events);
        }
      }
    }

    // Clean shutdown: clear active/connected state so omarchy.idle and the bar
    // never linger on stale data.
    devices_.clear();
    fd_to_id_.clear();
    active_ = false;
    publish_state(true);
    return 0;
  }

 private:
  static int open_netlink() {
    int fd = socket(AF_NETLINK, SOCK_RAW | SOCK_NONBLOCK | SOCK_CLOEXEC,
                    NETLINK_KOBJECT_UEVENT);
    if (fd < 0) return -1;

    int rcvbuf = 256 * 1024;
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));

    struct sockaddr_nl addr {};
    addr.nl_family = AF_NETLINK;
    addr.nl_pid = 0;
    addr.nl_groups = 1;  // kernel uevents
    if (bind(fd, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) < 0) {
      close(fd);
      return -1;
    }
    return fd;
  }

  bool add_epoll(int fd) const noexcept {
    struct epoll_event ev {};
    ev.events = EPOLLIN;
    ev.data.fd = fd;
    return epoll_ctl(epoll_fd_.get(), EPOLL_CTL_ADD, fd, &ev) == 0;
  }

  void remove_device(const std::string& id) {
    auto it = devices_.find(id);
    if (it == devices_.end()) return;
    int fd = it->second.fd.get();
    if (fd >= 0) {
      (void)epoll_ctl(epoll_fd_.get(), EPOLL_CTL_DEL, fd, nullptr);
      fd_to_id_.erase(fd);
    }
    devices_.erase(it);
    if (devices_.empty() && active_) {
      active_ = false;
      arm_timer_ms(grace_timer_fd_.get(), 0);
    }
  }

  void handle_netlink() {
    std::array<char, 4096> buf {};
    bool relevant = false;
    while (true) {
      ssize_t n = recv(netlink_fd_.get(), buf.data(), buf.size(), MSG_DONTWAIT);
      if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) break;
        if (errno == ENOBUFS) {
          relevant = true;
          continue;
        }
        break;
      }
      if (n == 0) break;
      if (uevent_is_relevant(std::string_view(buf.data(), static_cast<size_t>(n)))) {
        relevant = true;
      }
    }
    if (relevant) {
      // Coalesce multi-interface USB hotplug bursts and give udev time to
      // apply uaccess ACLs before opening newly added event nodes.
      arm_timer_ms(rescan_timer_fd_.get(), 150);
    }
  }

  void rescan_devices() {
    DIR* dir = opendir("/dev/input");
    if (!dir) return;

    std::map<std::string, bool> present;
    while (struct dirent* ent = readdir(dir)) {
      std::string_view name(ent->d_name);
      if (!name.starts_with("event")) continue;
      if (!is_numeric_name(ent->d_name + 5)) continue;
      present[std::string(name)] = true;
    }
    closedir(dir);

    std::vector<std::string> stale;
    for (const auto& [id, _] : devices_) {
      if (present.find(id) == present.end()) stale.push_back(id);
    }
    for (const auto& id : stale) {
      remove_device(id);
    }

    for (const auto& [id, _] : present) {
      if (auto it = devices_.find(id); it != devices_.end()) {
        // Refresh battery telemetry for already-open devices (e.g. after
        // power_supply uevents).
        if (auto batt = read_controller_battery(id)) {
          it->second.state.battery = batt->capacity;
          it->second.state.battery_status = batt->status;
        } else {
          it->second.state.battery = std::nullopt;
          it->second.state.battery_status.clear();
        }
        continue;
      }

      OpenDevice dev;
      if (probe_gamepad(id, dev)) {
        const int fd = dev.fd.get();
        if (add_epoll(fd)) {
          fd_to_id_[fd] = id;
          devices_.emplace(id, std::move(dev));
        }
      }
    }
  }

  void handle_input_fd(int fd, uint32_t epoll_events) {
    auto id_it = fd_to_id_.find(fd);
    if (id_it == fd_to_id_.end()) {
      (void)epoll_ctl(epoll_fd_.get(), EPOLL_CTL_DEL, fd, nullptr);
      return;
    }
    std::string id = id_it->second;
    auto dev_it = devices_.find(id);
    if (dev_it == devices_.end()) {
      fd_to_id_.erase(id_it);
      return;
    }

    if ((epoll_events & (EPOLLERR | EPOLLHUP)) != 0) {
      remove_device(id);
      publish_state(false);
      return;
    }

    std::array<struct input_event, 32> events {};
    bool saw_activity = false;
    bool saw_guide_press = false;
    bool disconnected = false;

    while (true) {
      ssize_t n = read(fd, events.data(), sizeof(events));
      if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) break;
        if (errno == EINTR) continue;
        disconnected = true;
        break;
      }
      if (n == 0) {
        disconnected = true;
        break;
      }
      const size_t count = static_cast<size_t>(n) / sizeof(struct input_event);
      for (size_t i = 0; i < count; ++i) {
        if (is_guide_button_press(events[i])) {
          saw_guide_press = true;
        }
        if (is_activity_event(events[i], dev_it->second.tracker)) {
          saw_activity = true;
        }
      }
    }

    if (disconnected) {
      remove_device(id);
      publish_state(false);
      return;
    }

    if (saw_activity) {
      arm_timer_ms(grace_timer_fd_.get(), grace_ms_);
      if (!active_) {
        active_ = true;
        publish_state(false);
      }
    }

    if (saw_guide_press) {
      const int64_t now = monotonic_ms();
      if (!is_steam_running(home_dir_) && debouncer_.allow(now)) {
        launch_steam_bigpicture();
      }
    }
  }

  void publish_state(bool force) {
    if (state_path_.empty()) return;

    std::vector<ControllerState> list;
    list.reserve(devices_.size());
    for (const auto& [_, dev] : devices_) {
      list.push_back(dev.state);
    }

    std::string payload = serialize_state_json(getpid(), active_, list);
    if (!force && payload == last_written_) return;
    if (write_file_atomic(state_path_, payload)) {
      last_written_ = std::move(payload);
    }
  }

  std::string state_path_;
  std::string home_dir_;
  int64_t grace_ms_ = 60000;
  bool active_ = false;
  std::string last_written_;
  LaunchDebouncer debouncer_;

  UniqueFd epoll_fd_;
  UniqueFd sig_fd_;
  UniqueFd netlink_fd_;
  UniqueFd grace_timer_fd_;
  UniqueFd rescan_timer_fd_;

  std::map<std::string, OpenDevice> devices_;
  std::unordered_map<int, std::string> fd_to_id_;
};

std::string default_state_path() {
  const char* runtime = std::getenv("XDG_RUNTIME_DIR");
  if (runtime && runtime[0] != '\0') {
    return std::string(runtime) + "/omarchy-gamepad.json";
  }
  return "";
}

}  // namespace

#endif  // OMARCHY_GAMEPADD_TESTING

}  // namespace omarchy::gamepad

#ifndef OMARCHY_GAMEPADD_TESTING

int main(int argc, char** argv) {
  std::string state_path = omarchy::gamepad::default_state_path();
  int grace_seconds = 60;

  for (int i = 1; i < argc; ++i) {
    std::string_view arg(argv[i]);
    if (arg == "--state-file" && i + 1 < argc) {
      state_path = argv[++i];
    } else if (arg == "--grace-seconds" && i + 1 < argc) {
      char* end = nullptr;
      errno = 0;
      long val = std::strtol(argv[++i], &end, 10);
      if (errno == 0 && end && *end == '\0' && val >= 1 && val <= 3600) {
        grace_seconds = static_cast<int>(val);
      }
    } else if (arg == "--help" || arg == "-h") {
      std::printf(
          "Usage: omarchy-gamepadd [--state-file PATH] [--grace-seconds N]\n");
      return 0;
    }
  }

  omarchy::gamepad::Daemon daemon(std::move(state_path), grace_seconds);
  return daemon.run();
}

#endif
