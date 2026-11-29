#include "omarchy-gamepadd.hpp"

#include <dirent.h>
#include <fcntl.h>
#include <linux/netlink.h>
#include <signal.h>
#include <sys/epoll.h>
#include <sys/inotify.h>
#include <sys/ioctl.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/timerfd.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <sys/xattr.h>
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

// Distinguish digital D-pad hats (-1..1) from analog axes that hid-steam maps
// onto ABS_HAT0X..ABS_HAT2Y (trackpads -32767..32767 and triggers 0..32767).
bool is_discrete_hat_axis(uint16_t code, const AxisRange* range) noexcept {
  if (code < ABS_HAT0X || code > ABS_HAT3Y) return false;
  if (!range) return true;
  return range->minimum >= -1 && range->maximum <= 1 &&
         range->maximum > range->minimum;
}

bool is_stick_axis(uint16_t code,
                   const AxisRange& range,
                   bool has_rx_ry) noexcept {
  switch (code) {
    case ABS_X:
    case ABS_Y:
    case ABS_RX:
    case ABS_RY:
      return true;
    case ABS_Z:
    case ABS_RZ:
      // Xbox Bluetooth / 8BitDo D-input / generic pads without ABS_RX/ABS_RY
      // map the right stick onto ABS_Z/ABS_RZ (triggers move to BRAKE/GAS).
      return !has_rx_ry;
    case ABS_HAT0X:
    case ABS_HAT0Y:
    case ABS_HAT1X:
    case ABS_HAT1Y:
      // Wide-range trackpads/sticks mapped onto HAT0/HAT1 by hid-steam.
      return !is_discrete_hat_axis(code, &range);
    default:
      return false;
  }
}

int32_t expected_neutral(uint16_t code,
                         const AxisRange& range,
                         bool has_rx_ry) noexcept {
  if ((range.minimum < 0 && range.maximum > 0) ||
      is_stick_axis(code, range, has_rx_ry)) {
    return static_cast<int32_t>(
        (static_cast<int64_t>(range.minimum) + range.maximum) / 2);
  }
  return range.minimum;
}

bool is_near_resting_anchor(uint16_t code,
                            const AxisRange& range,
                            bool has_rx_ry,
                            int32_t value,
                            int64_t threshold) noexcept {
  const int32_t neutral = expected_neutral(code, range, has_rx_ry);
  if (std::llabs(static_cast<int64_t>(value) - neutral) < threshold) {
    return true;
  }
  // For unknown unsigned non-trigger axes, also accept resting near midpoint.
  if (range.minimum >= 0 && !is_stick_axis(code, range, has_rx_ry) &&
      code != ABS_Z && code != ABS_RZ && code != ABS_GAS &&
      code != ABS_BRAKE && code != ABS_HAT2X && code != ABS_HAT2Y) {
    const int32_t mid = static_cast<int32_t>(
        (static_cast<int64_t>(range.minimum) + range.maximum) / 2);
    if (std::llabs(static_cast<int64_t>(value) - mid) < threshold) {
      return true;
    }
  }
  return false;
}

int64_t compute_axis_threshold(const AxisRange* range) noexcept {
  if (!range) return 1024;
  const int64_t span = static_cast<int64_t>(range->maximum) -
                       static_cast<int64_t>(range->minimum);
  const int64_t pct_threshold = span > 0 ? std::max<int64_t>(1, span / 5) : 1024;
  const int64_t flat_threshold =
      range->flat > 0 ? static_cast<int64_t>(range->flat) * 2 : 0;
  return std::max(pct_threshold, flat_threshold);
}

bool is_numeric_name(const char* name) noexcept {
  if (!name || *name == '\0') return false;
  for (const char* p = name; *p != '\0'; ++p) {
    if (*p < '0' || *p > '9') return false;
  }
  return true;
}

bool is_system_power_supply_name(std::string_view name) noexcept {
  return name.starts_with("BAT") || name.starts_with("AC") ||
         name.starts_with("ADP") || name.starts_with("ucsi") ||
         name.starts_with("macsmc");
}

bool ensure_parent_dir(std::string_view path) {
  auto slash = path.rfind('/');
  if (slash == std::string_view::npos || slash == 0) return true;
  std::string dir(path.substr(0, slash));
  if (mkdir(dir.c_str(), 0700) == 0 || errno == EEXIST) return true;
  return false;
}

bool proc_entry_is_live_steam(const std::string& entry_dir, uid_t my_uid) {
  struct stat st {};
  if (stat(entry_dir.c_str(), &st) != 0 || st.st_uid != my_uid) return false;

  auto comm = read_small_file(entry_dir + "/comm", 64);
  if (!comm || !is_steam_process_comm(*comm)) return false;

  // Reject zombies/dead processes if /proc/<pid>/stat is present.
  if (auto stat_raw = read_small_file(entry_dir + "/stat", 256)) {
    if (!is_proc_stat_alive(*stat_raw)) return false;
  }
  return true;
}

#ifndef OMARCHY_GAMEPADD_TESTING
int64_t monotonic_ms() noexcept {
  struct timespec ts {};
  if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
  return static_cast<int64_t>(ts.tv_sec) * 1000 +
         static_cast<int64_t>(ts.tv_nsec) / 1000000;
}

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

void write_stderr_literal(std::string_view msg) noexcept {
  size_t off = 0;
  while (off < msg.size()) {
    ssize_t n = write(STDERR_FILENO, msg.data() + off, msg.size() - off);
    if (n <= 0) break;
    off += static_cast<size_t>(n);
  }
}

void launch_steam_bigpicture() {
  if (!has_executable_in_path("steam")) return;

  const bool use_uwsm = has_executable_in_path("uwsm-app");
  const bool use_systemd_run = has_executable_in_path("systemd-run");
  if (!use_uwsm && !use_systemd_run) {
    // Never exec Steam directly inside omarchy-gamepad.service's 16M cgroup
    // and PrivateTmp/NoNewPrivileges sandbox.
    write_stderr_literal(
        "omarchy-gamepadd: cannot launch steam outside service sandbox "
        "(neither uwsm-app nor systemd-run found)\n");
    return;
  }

  pid_t pid = fork();
  if (pid != 0) return;

  // Restore default signal mask and dispositions before exec so uwsm-app's
  // SIGPIPE timeout trap and Steam's signal handling work normally.
  sigset_t empty;
  sigemptyset(&empty);
  (void)sigprocmask(SIG_SETMASK, &empty, nullptr);
  signal(SIGPIPE, SIG_DFL);
  signal(SIGCHLD, SIG_DFL);
  signal(SIGTERM, SIG_DFL);
  signal(SIGINT, SIG_DFL);
  signal(SIGHUP, SIG_DFL);

  (void)setsid();
  int devnull = open("/dev/null", O_RDWR);
  if (devnull >= 0) {
    (void)dup2(devnull, STDIN_FILENO);
    (void)dup2(devnull, STDOUT_FILENO);
    if (devnull > STDERR_FILENO) close(devnull);
  }

  if (use_uwsm) {
    // Launch as a transient user service rather than a scope so Steam does not
    // inherit this daemon's PrivateTmp/NoNewPrivileges namespaces. Wait for
    // uwsm-app's handoff exit status so runtime app-daemon failures fall back
    // to systemd-run.
    pid_t uwsm_pid = fork();
    if (uwsm_pid == 0) {
      char arg0[] = "uwsm-app";
      char arg1[] = "-t";
      char arg2[] = "service";
      char arg3[] = "--";
      char arg4[] = "steam";
      char arg5[] = "-bigpicture";
      char* const argv[] = {arg0, arg1, arg2, arg3, arg4, arg5, nullptr};
      execvp(arg0, argv);
      _exit(127);
    }
    if (uwsm_pid > 0) {
      int status = 0;
      while (waitpid(uwsm_pid, &status, 0) < 0) {
        if (errno != EINTR) break;
      }
      if (WIFEXITED(status) && WEXITSTATUS(status) == 0) {
        _exit(0);
      }
    }
  }

  if (use_systemd_run) {
    char arg0[] = "systemd-run";
    char arg1[] = "--user";
    char arg2[] = "--quiet";
    char arg3[] = "--collect";
    char arg4[] = "--";
    char arg5[] = "steam";
    char arg6[] = "-bigpicture";
    char* const argv[] = {arg0, arg1, arg2, arg3, arg4, arg5, arg6, nullptr};
    execvp(arg0, argv);
  }

  write_stderr_literal(
      "omarchy-gamepadd: failed to exec uwsm-app or systemd-run for steam\n");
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

bool parse_cli_args(int argc,
                    const char* const* argv,
                    CliOptions& out,
                    std::string& error) {
  error.clear();
  for (int i = 1; i < argc; ++i) {
    std::string_view arg(argv[i]);
    if (arg == "--help" || arg == "-h") {
      out.show_help = true;
      return true;
    }
    if (arg == "--state-file") {
      if (i + 1 >= argc || argv[i + 1][0] == '\0') {
        error = "missing value for --state-file";
        return false;
      }
      out.state_path = argv[++i];
      continue;
    }
    if (arg == "--grace-seconds") {
      if (i + 1 >= argc) {
        error = "missing value for --grace-seconds";
        return false;
      }
      const char* raw = argv[++i];
      char* end = nullptr;
      errno = 0;
      long val = std::strtol(raw, &end, 10);
      if (errno != 0 || !end || end == raw || *end != '\0' || val < 1 ||
          val > 3600) {
        error = "invalid --grace-seconds (expected integer 1..3600)";
        return false;
      }
      out.grace_seconds = static_cast<int>(val);
      continue;
    }
    error = "unknown option: ";
    error.append(arg);
    return false;
  }
  return true;
}

bool is_event_device_name(std::string_view name) noexcept {
  if (!name.starts_with("event") || name.size() <= 5) return false;
  for (size_t i = 5; i < name.size(); ++i) {
    if (name[i] < '0' || name[i] > '9') return false;
  }
  return true;
}

bool test_bit(std::span<const unsigned long> bits, unsigned int bit) noexcept {
  const size_t word = bit / kBitsPerLong;
  if (word >= bits.size()) return false;
  return (bits[word] & (1UL << (bit % kBitsPerLong))) != 0;
}

int64_t input_event_time_ms(const struct input_event& ev,
                            int64_t fallback_ms) noexcept {
  if (ev.input_event_sec == 0 && ev.input_event_usec == 0) {
    return fallback_ms;
  }
  return static_cast<int64_t>(ev.input_event_sec) * 1000 +
         static_cast<int64_t>(ev.input_event_usec) / 1000;
}

std::optional<uid_t> parse_seat_active_uid(std::string_view content) noexcept {
  size_t pos = 0;
  while (pos < content.size()) {
    size_t end = content.find('\n', pos);
    if (end == std::string_view::npos) end = content.size();
    std::string_view line = content.substr(pos, end - pos);
    if (line.starts_with("ACTIVE_UID=")) {
      std::string raw = trim_copy(line.substr(11));
      if (raw.empty()) return std::nullopt;
      char* num_end = nullptr;
      errno = 0;
      unsigned long val = std::strtoul(raw.c_str(), &num_end, 10);
      if (errno != 0 || !num_end || num_end == raw.c_str() ||
          *num_end != '\0' || val > std::numeric_limits<uid_t>::max()) {
        return std::nullopt;
      }
      return static_cast<uid_t>(val);
    }
    pos = end + 1;
  }
  return std::nullopt;
}

// Parses Linux POSIX ACL binary xattr (system.posix_acl_access).
// If any ACL_USER (tag 0x0002) entry is present (logind uaccess), requires
// that uid has read permission (0x04) in one of them. If no ACL_USER entries
// exist, returns true so callers fall back to standard access(R_OK) checks.
bool posix_acl_allows_uid(std::span<const uint8_t> acl_xattr,
                          uid_t uid) noexcept {
  struct AclHeader {
    uint32_t version;
  };
  struct AclEntry {
    uint16_t tag;
    uint16_t perm;
    uint32_t id;
  };
  constexpr uint32_t kAclVersion = 2;
  constexpr uint16_t kAclUser = 0x0002;
  constexpr uint16_t kAclRead = 0x04;

  if (acl_xattr.size() < sizeof(AclHeader)) return true;
  AclHeader hdr {};
  std::memcpy(&hdr, acl_xattr.data(), sizeof(hdr));
  if (hdr.version != kAclVersion) return true;

  const size_t body = acl_xattr.size() - sizeof(AclHeader);
  if (body % sizeof(AclEntry) != 0) return true;
  const size_t count = body / sizeof(AclEntry);

  bool saw_acl_user = false;
  bool uid_allowed = false;
  for (size_t i = 0; i < count; ++i) {
    AclEntry entry {};
    std::memcpy(&entry, acl_xattr.data() + sizeof(AclHeader) + i * sizeof(AclEntry),
                sizeof(entry));
    if (entry.tag == kAclUser) {
      saw_acl_user = true;
      if (entry.id == static_cast<uint32_t>(uid) && (entry.perm & kAclRead) != 0) {
        uid_allowed = true;
      }
    }
  }
  return !saw_acl_user || uid_allowed;
}

bool is_gamepad_caps(std::span<const unsigned long> ev_bits,
                     std::span<const unsigned long> key_bits,
                     std::span<const unsigned long> abs_bits,
                     std::span<const unsigned long> prop_bits) noexcept {
  // Never treat standalone IMU / motion sensor nodes or drawing tablets
  // (whose ExpressKeys can alias BTN_GAMEPAD/BTN_A) as gamepads.
  if (test_bit(prop_bits, INPUT_PROP_ACCELEROMETER)) return false;

  if (!test_bit(ev_bits, EV_KEY)) return false;
  if (test_bit(key_bits, BTN_STYLUS) || test_bit(key_bits, BTN_TOOL_PEN)) {
    return false;
  }

  const bool has_gamepad_btn = test_bit(key_bits, BTN_GAMEPAD) ||
                               test_bit(key_bits, BTN_TRIGGER) ||
                               test_bit(key_bits, BTN_THUMB);
  if (has_gamepad_btn) return true;

  // Reject mice/touchpads (e.g. Steam Controller Puck lizard-mode mouse).
  if (test_bit(key_bits, BTN_LEFT)) return false;

  const bool has_gamepad_axes =
      test_bit(ev_bits, EV_ABS) &&
      (test_bit(abs_bits, ABS_X) || test_bit(abs_bits, ABS_Y) ||
       test_bit(abs_bits, ABS_HAT0X));
  if (!has_gamepad_axes) return false;

  // Accept controllers exposing BTN_MODE, or standalone Joy-Con (L) which
  // exposes BTN_THUMBL / BTN_DPAD_* / BTN_TL without BTN_SOUTH or BTN_MODE.
  if (test_bit(key_bits, BTN_MODE) || test_bit(key_bits, BTN_THUMBL) ||
      test_bit(key_bits, BTN_DPAD_UP)) {
    return true;
  }

  return false;
}

void AxisTracker::set_range(uint16_t code, AxisRange range) {
  if (code == ABS_RX || code == ABS_RY) has_rx_ry_ = true;
  ranges_[code] = range;
}

void AxisTracker::seed_axis(uint16_t code,
                            AxisRange range,
                            int32_t current_value) {
  if (code == ABS_RX || code == ABS_RY) has_rx_ry_ = true;
  ranges_[code] = range;
  auto& st = states_[code];
  st.initialized = true;
  st.last_value = current_value;

  if (is_discrete_hat_axis(code, &range)) {
    st.baseline = 0;
    st.displaced = (current_value != 0);
    return;
  }

  const int32_t neutral = expected_neutral(code, range, has_rx_ry_);
  const int64_t threshold = compute_axis_threshold(&range);
  if (is_near_resting_anchor(code, range, has_rx_ry_, current_value,
                             threshold)) {
    // Mild resting stick drift: calibrate around the observed rest position.
    st.baseline = current_value;
    st.displaced = false;
  } else {
    // Axis is already held away from neutral on hotplug; keep expected neutral.
    st.baseline = neutral;
    st.displaced = true;
  }
}

void AxisTracker::resync_value(uint16_t code, int32_t current_value) {
  const AxisRange* range = nullptr;
  if (auto it = ranges_.find(code); it != ranges_.end()) {
    range = &it->second;
  }
  auto& st = states_[code];
  if (!st.initialized) {
    if (range) {
      seed_axis(code, *range, current_value);
    } else {
      st.initialized = true;
      st.baseline = current_value;
      st.last_value = current_value;
      st.displaced = false;
    }
    return;
  }

  st.last_value = current_value;
  if (is_discrete_hat_axis(code, range)) {
    st.displaced = (current_value != 0);
    return;
  }

  const int64_t threshold = compute_axis_threshold(range);
  const int64_t delta =
      std::llabs(static_cast<int64_t>(current_value) - st.baseline);
  if (delta >= threshold) {
    st.displaced = true;
  } else if (delta < threshold / 2) {
    st.displaced = false;
  }
}

bool AxisTracker::on_abs_event(uint16_t code, int32_t value) {
  const AxisRange* range = nullptr;
  if (auto it = ranges_.find(code); it != ranges_.end()) {
    range = &it->second;
  }

  auto& st = states_[code];
  if (is_discrete_hat_axis(code, range)) {
    if (!st.initialized) {
      st.initialized = true;
      st.baseline = 0;
      st.last_value = value;
      st.displaced = (value != 0);
      return value != 0;
    }
    if (value != st.last_value) {
      st.last_value = value;
      st.displaced = (value != 0);
      return true;
    }
    return false;
  }

  const int64_t threshold = compute_axis_threshold(range);
  if (!st.initialized) {
    st.initialized = true;
    st.last_value = value;
    if (range) {
      const int32_t neutral = expected_neutral(code, *range, has_rx_ry_);
      if (!is_near_resting_anchor(code, *range, has_rx_ry_, value, threshold)) {
        st.baseline = neutral;
        st.displaced = true;
        return true;
      }
    }
    st.baseline = value;
    st.displaced = false;
    return false;
  }

  const int64_t delta_from_rest =
      std::llabs(static_cast<int64_t>(value) - static_cast<int64_t>(st.baseline));
  const int64_t delta_from_last =
      std::llabs(static_cast<int64_t>(value) - static_cast<int64_t>(st.last_value));
  const int64_t step = std::max<int64_t>(1, threshold / 4);

  if (delta_from_rest >= threshold) {
    const bool newly_displaced = !st.displaced;
    st.displaced = true;
    if (newly_displaced || delta_from_last >= step) {
      st.last_value = value;
      return true;
    }
    return false;
  }

  if (delta_from_rest < threshold / 2) {
    const bool returning_to_rest = st.displaced;
    st.displaced = false;
    st.last_value = value;
    return returning_to_rest;
  }

  return false;
}

bool is_touch_pad_axis(uint16_t code, TouchPadProfile profile) noexcept {
  switch (profile) {
    case TouchPadProfile::kSteam2015:
      return code == ABS_HAT0X || code == ABS_HAT0Y || code == ABS_RX ||
             code == ABS_RY;
    case TouchPadProfile::kSteamDeckIbex:
      return code == ABS_HAT0X || code == ABS_HAT0Y || code == ABS_HAT1X ||
             code == ABS_HAT1Y;
    case TouchPadProfile::kNone:
      return false;
  }
  return false;
}

bool AxisTracker::has_displaced() const noexcept {
  for (const auto& [_, st] : states_) {
    if (st.displaced) return true;
  }
  return false;
}

bool AxisTracker::has_displaced_chord_axis(
    TouchPadProfile profile) const noexcept {
  for (const auto& [code, st] : states_) {
    if (st.displaced && !is_touch_pad_axis(code, profile)) return true;
  }
  return false;
}

void AxisTracker::clear() {
  has_rx_ry_ = false;
  ranges_.clear();
  states_.clear();
}

bool DeviceInputState::is_chord_key(uint16_t code) const noexcept {
  if (code == BTN_MODE) return false;
  // On 2015 Steam Controllers (28de:1102/1142), hid-steam reports capacitive
  // trackpad touch as BTN_THUMB/BTN_THUMB2; a resting thumb is not a chord.
  if (touch_pad_profile_ == TouchPadProfile::kSteam2015 &&
      (code == BTN_THUMB || code == BTN_THUMB2)) {
    return false;
  }
  return true;
}

bool DeviceInputState::is_chord_axis(uint16_t code) const noexcept {
  return !is_touch_pad_axis(code, touch_pad_profile_);
}

EventAction DeviceInputState::on_event(const struct input_event& ev,
                                       int64_t now_ms) {
  if (ev.type == EV_SYN) {
    if (ev.code == SYN_DROPPED) {
      dropping_sync_ = true;
      guide_press_ms_.reset();
      guide_chord_used_ = false;
      return {};
    }
    if (ev.code == SYN_REPORT && dropping_sync_) {
      dropping_sync_ = false;
      return EventAction{false, false, true};
    }
    return {};
  }

  if (dropping_sync_) return {};

  if (ev.type == EV_KEY) {
    if (ev.value == 1) {
      held_keys_.insert(ev.code);
      if (ev.code == BTN_MODE) {
        guide_press_ms_ = now_ms;
        // If another non-touch button or non-trackpad axis is already held when
        // Guide goes down, treat this as a chord rather than a standalone tap.
        bool pre_held = tracker_.has_displaced_chord_axis(touch_pad_profile_);
        if (!pre_held) {
          for (uint16_t k : held_keys_) {
            if (is_chord_key(k)) {
              pre_held = true;
              break;
            }
          }
        }
        guide_chord_used_ = pre_held;
      } else if (guide_press_ms_.has_value() && is_chord_key(ev.code)) {
        guide_chord_used_ = true;
      }
      return EventAction{true, false, false};
    }
    if (ev.value == 0) {
      held_keys_.erase(ev.code);
      bool launch = false;
      if (ev.code == BTN_MODE && guide_press_ms_.has_value()) {
        const int64_t held_ms = now_ms - *guide_press_ms_;
        if (!guide_chord_used_ && held_ms >= 0 &&
            held_ms <= kGuideShortPressMaxMs) {
          launch = true;
        }
        guide_press_ms_.reset();
        guide_chord_used_ = false;
      }
      return EventAction{true, launch, false};
    }
    return {};
  }

  if (ev.type == EV_ABS) {
    const bool act = tracker_.on_abs_event(ev.code, ev.value);
    if (act && guide_press_ms_.has_value() && is_chord_axis(ev.code)) {
      // D-pad or stick movement while Guide is held is a chord, not a tap.
      guide_chord_used_ = true;
    }
    return EventAction{act, false, false};
  }

  return {};
}

void DeviceInputState::resync_keys(
    std::span<const unsigned long> key_state_bits) {
  held_keys_.clear();
  guide_press_ms_.reset();
  guide_chord_used_ = false;
  for (unsigned int code = 0; code <= KEY_MAX; ++code) {
    if (test_bit(key_state_bits, code)) {
      held_keys_.insert(static_cast<uint16_t>(code));
    }
  }
}

bool DeviceInputState::has_held_input() const noexcept {
  return !held_keys_.empty() || tracker_.has_displaced();
}

void DeviceInputState::clear() {
  tracker_.clear();
  held_keys_.clear();
  dropping_sync_ = false;
  touch_pad_profile_ = TouchPadProfile::kNone;
  guide_press_ms_.reset();
  guide_chord_used_ = false;
}

bool ActivityController::on_activity(int64_t now_ms) noexcept {
  last_event_ms_ = now_ms;
  if (!active_) {
    active_ = true;
    return true;
  }
  return false;
}

GraceExpiryAction ActivityController::on_grace_expired(
    int64_t now_ms,
    bool any_held,
    uint64_t expirations,
    int64_t* next_timer_ms) noexcept {
  if (expirations == 0 || !active_) return GraceExpiryAction::kNone;

  if (any_held) {
    const int64_t elapsed = now_ms - last_event_ms_;
    if (elapsed >= 0 && elapsed < max_held_extend_ms_) {
      if (next_timer_ms) {
        *next_timer_ms =
            std::min(grace_ms_, max_held_extend_ms_ - elapsed);
      }
      return GraceExpiryAction::kExtend;
    }
  }

  active_ = false;
  return GraceExpiryAction::kDeactivate;
}

bool ActivityController::deactivate() noexcept {
  if (!active_) return false;
  active_ = false;
  return true;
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

UeventKind classify_uevent(std::string_view payload) noexcept {
  size_t pos = 0;
  while (pos < payload.size()) {
    size_t end = payload.find('\0', pos);
    if (end == std::string_view::npos) end = payload.size();
    std::string_view line = payload.substr(pos, end - pos);
    if (line == "SUBSYSTEM=input") return UeventKind::kInput;
    if (line == "SUBSYSTEM=power_supply") return UeventKind::kPowerSupply;
    pos = end + 1;
  }
  return UeventKind::kNone;
}

bool uevent_is_relevant(std::string_view payload) noexcept {
  return classify_uevent(payload) != UeventKind::kNone;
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
  constexpr std::string_view kReplacement = "\xef\xbf\xbd";
  std::string out;
  out.reserve(input.size() + 8);

  size_t i = 0;
  while (i < input.size()) {
    const unsigned char c = static_cast<unsigned char>(input[i]);
    if (c < 0x80) {
      ++i;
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
            std::snprintf(esc, sizeof(esc), "\\u%04x",
                          static_cast<unsigned>(c));
            out += esc;
          } else {
            out.push_back(static_cast<char>(c));
          }
          break;
      }
      continue;
    }

    // Validate UTF-8 multibyte sequences so truncated EVIOCGNAME buffers never
    // emit malformed JSON.
    size_t len = 0;
    uint32_t cp = 0;
    if ((c & 0xE0) == 0xC0) {
      len = 2;
      cp = c & 0x1F;
    } else if ((c & 0xF0) == 0xE0) {
      len = 3;
      cp = c & 0x0F;
    } else if ((c & 0xF8) == 0xF0) {
      len = 4;
      cp = c & 0x07;
    }

    bool valid = (len >= 2) && (i + len <= input.size());
    if (valid) {
      for (size_t j = 1; j < len; ++j) {
        const unsigned char cont = static_cast<unsigned char>(input[i + j]);
        if ((cont & 0xC0) != 0x80) {
          valid = false;
          break;
        }
        cp = (cp << 6) | (cont & 0x3F);
      }
      if (valid) {
        if ((len == 2 && cp < 0x80) || (len == 3 && cp < 0x800) ||
            (len == 4 && (cp < 0x10000 || cp > 0x10FFFF)) ||
            (cp >= 0xD800 && cp <= 0xDFFF)) {
          valid = false;
        }
      }
    }

    if (valid) {
      out.append(input.substr(i, len));
      i += len;
    } else {
      out.append(kReplacement);
      ++i;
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
  return trim_copy(comm) == "steam";
}

bool is_proc_stat_alive(std::string_view stat_content) noexcept {
  auto rparen = stat_content.rfind(')');
  if (rparen == std::string_view::npos || rparen + 2 >= stat_content.size()) {
    return false;
  }
  const char state = stat_content[rparen + 2];
  return state != 'Z' && state != 'X' && state != 'x';
}

bool is_steam_running(std::string_view home_dir, std::string_view proc_root) {
  const uid_t my_uid = getuid();

  if (!home_dir.empty()) {
    std::string pid_path(home_dir);
    pid_path += "/.steam/steam.pid";
    if (auto content = read_small_file(pid_path, 32)) {
      if (auto pid = parse_pid_string(*content)) {
        std::string entry_dir(proc_root);
        entry_dir.push_back('/');
        entry_dir += std::to_string(static_cast<long long>(*pid));
        if (proc_entry_is_live_steam(entry_dir, my_uid)) return true;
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

    if (proc_entry_is_live_steam(entry_dir, my_uid)) {
      found = true;
      break;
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
      std::vector<std::string> entries;
      while (struct dirent* ent = readdir(dir)) {
        std::string_view name(ent->d_name);
        if (name == "." || name == "..") continue;
        entries.emplace_back(name);
      }
      closedir(dir);
      std::sort(entries.begin(), entries.end());

      for (const auto& name : entries) {
        std::string item = ps_dir + "/" + name;

        if (auto type_raw = read_small_file(item + "/type", 32)) {
          if (trim_copy(*type_raw) != "Battery") continue;
        }

        if (auto scope = read_small_file(item + "/scope", 32)) {
          if (trim_copy(*scope) != "Device") continue;
        } else {
          if (is_system_power_supply_name(name)) continue;
          // Without an explicit scope file, only accept batteries under a
          // USB, HID, or Bluetooth device ancestor (not bare /input).
          if (cur.find("/usb") == std::string::npos &&
              cur.find("/hid") == std::string::npos &&
              cur.find("/bluetooth") == std::string::npos) {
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
        if (cap < 0 || cap > 100) continue;

        BatteryInfo info;
        info.capacity = static_cast<int>(cap);
        if (auto status_raw = read_small_file(item + "/status", 32)) {
          info.status = trim_copy(*status_raw);
        }
        return info;
      }
    }

    auto slash = cur.rfind('/');
    if (slash == std::string::npos || slash == 0) break;
    cur.resize(slash);
  }

  return std::nullopt;
}

bool write_file_atomic(std::string_view path, std::string_view content) {
  if (path.empty() || !ensure_parent_dir(path)) return false;

  std::string tmpl;
  auto slash = path.rfind('/');
  if (slash == std::string_view::npos) {
    tmpl = ".";
    tmpl.append(path);
    tmpl += ".tmp.XXXXXX";
  } else {
    tmpl.append(path.substr(0, slash + 1));
    tmpl.push_back('.');
    tmpl.append(path.substr(slash + 1));
    tmpl += ".tmp.XXXXXX";
  }

  std::vector<char> tmpl_buf(tmpl.begin(), tmpl.end());
  tmpl_buf.push_back('\0');

  UniqueFd fd(mkostemp(tmpl_buf.data(), O_CLOEXEC));
  if (!fd.valid()) return false;
  std::string tmp_path(tmpl_buf.data());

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

constexpr uint64_t kTokenSignal = 1;
constexpr uint64_t kTokenNetlink = 2;
constexpr uint64_t kTokenInotify = 3;
constexpr uint64_t kTokenGraceTimer = 4;
constexpr uint64_t kTokenRescanTimer = 5;
constexpr uint64_t kFirstDeviceToken = 100;

struct NodeIdentity {
  dev_t st_dev = 0;
  ino_t st_ino = 0;
  dev_t st_rdev = 0;

  bool operator==(const NodeIdentity&) const noexcept = default;
};

struct OpenDevice {
  uint64_t token = 0;
  NodeIdentity node_id {};
  UniqueFd fd;
  ControllerState state;
  DeviceInputState input;
  std::vector<uint16_t> abs_codes;
};

enum class ProbeResult {
  kGamepad,
  kNotGamepad,
  kAccessDenied,
  kUnavailable,
};

std::string resolve_seat_path() {
  std::string seat = "seat0";
  if (const char* env_seat = std::getenv("XDG_SEAT");
      env_seat && env_seat[0] != '\0') {
    std::string_view sv(env_seat);
    bool ok = true;
    for (char c : sv) {
      if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
            (c >= '0' && c <= '9') || c == '-' || c == '_')) {
        ok = false;
        break;
      }
    }
    if (ok) seat.assign(sv);
  }
  return "/run/systemd/seats/" + seat;
}

bool is_seat_active_for_uid(const std::string& seat_path, uid_t my_uid) {
  if (auto content = read_small_file(seat_path, 512)) {
    // Logind manages this seat: an omitted ACTIVE_UID means an unused VT or
    // greeter with no active user session, so deny access.
    auto active_uid = parse_seat_active_uid(*content);
    return active_uid.has_value() && *active_uid == my_uid;
  }
  return true;
}

bool device_accessible_for_active_seat(const std::string& dev_path,
                                       const std::string& seat_path,
                                       uid_t my_uid) {
  if (access(dev_path.c_str(), R_OK) != 0) return false;
  if (!is_seat_active_for_uid(seat_path, my_uid)) return false;

  std::array<uint8_t, 512> acl_buf {};
  ssize_t n = getxattr(dev_path.c_str(), "system.posix_acl_access",
                       acl_buf.data(), acl_buf.size());
  if (n > 0) {
    return posix_acl_allows_uid(
        std::span<const uint8_t>(acl_buf.data(), static_cast<size_t>(n)),
        my_uid);
  }
  return true;
}

ProbeResult probe_gamepad(const std::string& event_name,
                          const NodeIdentity& node_id,
                          OpenDevice& out) {
  std::string dev_path = "/dev/input/" + event_name;
  UniqueFd fd(open(dev_path.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC));
  if (!fd.valid()) {
    return (errno == EACCES || errno == EPERM) ? ProbeResult::kAccessDenied
                                               : ProbeResult::kUnavailable;
  }

  // Request monotonic timestamps on evdev events so queued Guide press/release
  // durations are immune to daemon stalls and wall-clock adjustments.
  int clk_id = CLOCK_MONOTONIC;
  (void)ioctl(fd.get(), EVIOCSCLOCKID, &clk_id);

  std::array<unsigned long, words_for(EV_MAX)> ev_bits {};
  std::array<unsigned long, words_for(KEY_MAX)> key_bits {};
  std::array<unsigned long, words_for(ABS_MAX)> abs_bits {};
  std::array<unsigned long, words_for(INPUT_PROP_MAX)> prop_bits {};

  if (ioctl(fd.get(), EVIOCGBIT(0, sizeof(ev_bits)), ev_bits.data()) < 0) {
    return ProbeResult::kNotGamepad;
  }
  if (test_bit(ev_bits, EV_KEY)) {
    (void)ioctl(fd.get(), EVIOCGBIT(EV_KEY, sizeof(key_bits)), key_bits.data());
  }
  if (test_bit(ev_bits, EV_ABS)) {
    (void)ioctl(fd.get(), EVIOCGBIT(EV_ABS, sizeof(abs_bits)), abs_bits.data());
  }
  (void)ioctl(fd.get(), EVIOCGPROP(sizeof(prop_bits)), prop_bits.data());

  if (!is_gamepad_caps(ev_bits, key_bits, abs_bits, prop_bits)) {
    return ProbeResult::kNotGamepad;
  }

  struct input_id id {};
  (void)ioctl(fd.get(), EVIOCGID, &id);

  char name_buf[128] = {};
  if (ioctl(fd.get(), EVIOCGNAME(sizeof(name_buf) - 1), name_buf) < 0 ||
      name_buf[0] == '\0') {
    std::snprintf(name_buf, sizeof(name_buf), "Gamepad");
  }

  out.input.clear();
  if (id.vendor == 0x28de) {
    if (id.product == 0x1102 || id.product == 0x1142) {
      out.input.set_touch_pad_profile(TouchPadProfile::kSteam2015);
    } else if (id.product == 0x1205 || id.product == 0x1302 ||
               id.product == 0x1303 || id.product == 0x1304 ||
               id.product == 0x1305) {
      out.input.set_touch_pad_profile(TouchPadProfile::kSteamDeckIbex);
    }
  }
  out.abs_codes.clear();
  if (test_bit(ev_bits, EV_ABS)) {
    // Inform AxisTracker before seeding ABS_Z/ABS_RZ (codes 2/5) whether
    // ABS_RX/ABS_RY (codes 3/4) exist on this device.
    out.input.tracker().set_has_rx_ry(test_bit(abs_bits, ABS_RX) ||
                                      test_bit(abs_bits, ABS_RY));
    for (uint16_t code = 0; code <= ABS_MAX; ++code) {
      if (!test_bit(abs_bits, code)) continue;
      struct input_absinfo info {};
      if (ioctl(fd.get(), EVIOCGABS(code), &info) == 0) {
        out.abs_codes.push_back(code);
        out.input.tracker().seed_axis(
            code, AxisRange{info.minimum, info.maximum, info.flat}, info.value);
      }
    }
  }

  std::array<unsigned long, words_for(KEY_MAX)> key_state {};
  if (ioctl(fd.get(), EVIOCGKEY(sizeof(key_state)), key_state.data()) >= 0) {
    out.input.resync_keys(key_state);
  }

  out.node_id = node_id;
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
  return ProbeResult::kGamepad;
}

void resync_open_device(OpenDevice& dev) {
  // Drain stale queued events before snapshotting EVIOCGKEY/EVIOCGABS so old
  // buffered EV_ABS deflections do not replay after the snapshot.
  std::array<struct input_event, 32> discard {};
  for (int i = 0; i < 64; ++i) {
    ssize_t n = read(dev.fd.get(), discard.data(), sizeof(discard));
    if (n <= 0) break;
  }

  std::array<unsigned long, words_for(KEY_MAX)> key_state {};
  if (ioctl(dev.fd.get(), EVIOCGKEY(sizeof(key_state)), key_state.data()) >=
      0) {
    dev.input.resync_keys(key_state);
  }
  for (uint16_t code : dev.abs_codes) {
    struct input_absinfo info {};
    if (ioctl(dev.fd.get(), EVIOCGABS(code), &info) == 0) {
      dev.input.tracker().resync_value(code, info.value);
    }
  }
}

void arm_timer_ms(int tfd, int64_t ms) noexcept {
  struct itimerspec its {};
  if (ms > 0) {
    its.it_value.tv_sec = ms / 1000;
    its.it_value.tv_nsec = (ms % 1000) * 1000000L;
  }
  (void)timerfd_settime(tfd, 0, &its, nullptr);
}

uint64_t drain_timer(int tfd) noexcept {
  uint64_t total = 0;
  uint64_t expirations = 0;
  while (read(tfd, &expirations, sizeof(expirations)) ==
         static_cast<ssize_t>(sizeof(expirations))) {
    total += expirations;
  }
  return total;
}

class Daemon {
 public:
  Daemon(std::string state_path, int grace_seconds)
      : state_path_(std::move(state_path)),
        seat_path_(resolve_seat_path()),
        my_uid_(getuid()),
        activity_(static_cast<int64_t>(grace_seconds) * 1000) {
    const char* home = std::getenv("HOME");
    if (home) home_dir_ = home;
  }

  int run() {
    signal(SIGPIPE, SIG_IGN);
    signal(SIGCHLD, SIG_IGN);
    signal(SIGHUP, SIG_IGN);

    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGTERM);
    sigaddset(&mask, SIGINT);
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
    inotify_fd_.reset(open_input_inotify());
    if (!netlink_fd_.valid() && !inotify_fd_.valid()) {
      write_stderr_literal(
          "omarchy-gamepadd: failed to open both netlink and inotify\n");
      return 1;
    }
    if (!netlink_fd_.valid()) {
      write_stderr_literal(
          "omarchy-gamepadd: warning: netlink unavailable, battery hotplug "
          "updates disabled\n");
    }

    if (!add_epoll(sig_fd_.get(), kTokenSignal) ||
        !add_epoll(grace_timer_fd_.get(), kTokenGraceTimer) ||
        !add_epoll(rescan_timer_fd_.get(), kTokenRescanTimer)) {
      return 1;
    }
    if (netlink_fd_.valid() && !add_epoll(netlink_fd_.get(), kTokenNetlink)) {
      return 1;
    }
    if (inotify_fd_.valid() && !add_epoll(inotify_fd_.get(), kTokenInotify)) {
      return 1;
    }

    pending_device_rescan_ = true;
    pending_battery_refresh_ = true;
    rescan_devices();
    publish_state(true);

    std::array<struct epoll_event, 32> events {};
    bool running = true;
    int exit_code = 0;
    while (running) {
      int n = epoll_wait(epoll_fd_.get(), events.data(),
                         static_cast<int>(events.size()), -1);
      if (n < 0) {
        if (errno == EINTR) continue;
        write_stderr_literal("omarchy-gamepadd: epoll_wait failed\n");
        exit_code = 1;
        break;
      }

      for (int i = 0; i < n; ++i) {
        const uint64_t token = events[i].data.u64;
        if (token == kTokenSignal) {
          running = false;
          break;
        }
        if (token == kTokenNetlink) {
          handle_netlink();
        } else if (token == kTokenInotify) {
          handle_inotify();
        } else if (token == kTokenRescanTimer) {
          if (drain_timer(rescan_timer_fd_.get()) > 0) {
            rescan_armed_ = false;
            rescan_devices();
            publish_state(false);
          }
        } else if (token == kTokenGraceTimer) {
          const uint64_t expirations = drain_timer(grace_timer_fd_.get());
          int64_t next_ms = 0;
          const auto action = activity_.on_grace_expired(
              monotonic_ms(), any_device_held(), expirations, &next_ms);
          if (action == GraceExpiryAction::kExtend) {
            arm_timer_ms(grace_timer_fd_.get(), next_ms);
          } else if (action == GraceExpiryAction::kDeactivate) {
            publish_state(false);
          }
        } else {
          handle_input_token(token, events[i].events);
        }
      }

      if (state_dirty_) {
        publish_state(false);
      }
    }

    // Clean shutdown: clear active/connected state so omarchy.idle and the bar
    // never linger on stale data.
    devices_.clear();
    token_to_id_.clear();
    activity_.deactivate();
    publish_state(true);
    return exit_code;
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

  int open_input_inotify() {
    int fd = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if (fd < 0) return -1;
    // IN_ATTRIB catches systemd-udevd uaccess ACL grants and logind VT switches
    // without polling or missing slow udev runs.
    input_wd_ =
        inotify_add_watch(fd, "/dev/input", IN_CREATE | IN_ATTRIB | IN_DELETE);
    if (input_wd_ < 0) {
      close(fd);
      return -1;
    }
    // Also watch logind seat state so VT switches revoke/restore access even
    // when the user belongs to the input group.
    seat_wd_ = inotify_add_watch(fd, "/run/systemd/seats",
                                 IN_MOVED_TO | IN_CLOSE_WRITE | IN_CREATE);
    return fd;
  }

  bool add_epoll(int fd, uint64_t token) const noexcept {
    struct epoll_event ev {};
    ev.events = EPOLLIN;
    ev.data.u64 = token;
    return epoll_ctl(epoll_fd_.get(), EPOLL_CTL_ADD, fd, &ev) == 0;
  }

  void schedule_rescan(int64_t delay_ms) noexcept {
    // Do not push back an already-armed coalescing timer, preventing
    // starvation during continuous hotplug or power_supply bursts.
    if (!rescan_armed_) {
      rescan_armed_ = true;
      arm_timer_ms(rescan_timer_fd_.get(), delay_ms);
    }
  }

  bool any_device_held() const noexcept {
    for (const auto& [_, dev] : devices_) {
      if (dev.input.has_held_input()) return true;
    }
    return false;
  }

  void remove_device(const std::string& id) {
    auto it = devices_.find(id);
    if (it == devices_.end()) return;
    const int fd = it->second.fd.get();
    if (fd >= 0) {
      (void)epoll_ctl(epoll_fd_.get(), EPOLL_CTL_DEL, fd, nullptr);
    }
    token_to_id_.erase(it->second.token);
    devices_.erase(it);
    if (devices_.empty() && activity_.deactivate()) {
      arm_timer_ms(grace_timer_fd_.get(), 0);
    }
  }

  void handle_netlink() {
    std::array<char, 4096> buf {};
    bool schedule = false;
    while (true) {
      ssize_t n = recv(netlink_fd_.get(), buf.data(), buf.size(), MSG_DONTWAIT);
      if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) break;
        if (errno == ENOBUFS) {
          rejected_nodes_.clear();
          pending_device_rescan_ = true;
          pending_battery_refresh_ = true;
          schedule = true;
          continue;
        }
        break;
      }
      if (n == 0) break;
      const auto kind = classify_uevent(
          std::string_view(buf.data(), static_cast<size_t>(n)));
      if (kind == UeventKind::kInput) {
        pending_device_rescan_ = true;
        schedule = true;
      } else if (kind == UeventKind::kPowerSupply) {
        pending_battery_refresh_ = true;
        schedule = true;
      }
    }
    if (schedule) {
      schedule_rescan(150);
    }
  }

  void handle_inotify() {
    alignas(struct inotify_event) std::array<char, 4096> buf {};
    bool schedule = false;
    while (true) {
      ssize_t n = read(inotify_fd_.get(), buf.data(), buf.size());
      if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) break;
        if (errno == EINTR) continue;
        break;
      }
      if (n == 0) break;
      size_t off = 0;
      while (off + sizeof(struct inotify_event) <= static_cast<size_t>(n)) {
        const auto* ev =
            reinterpret_cast<const struct inotify_event*>(buf.data() + off);
        const size_t step = sizeof(struct inotify_event) + ev->len;
        if (off + step > static_cast<size_t>(n)) break;
        off += step;

        if ((ev->mask & IN_Q_OVERFLOW) != 0) {
          rejected_nodes_.clear();
          pending_device_rescan_ = true;
          schedule = true;
          continue;
        }
        if (seat_wd_ >= 0 && ev->wd == seat_wd_) {
          pending_device_rescan_ = true;
          schedule = true;
          continue;
        }
        if (ev->len > 0) {
          std::string_view name(ev->name, strnlen(ev->name, ev->len));
          if (is_event_device_name(name)) {
            rejected_nodes_.erase(std::string(name));
            pending_device_rescan_ = true;
            schedule = true;
          }
        }
      }
    }
    if (schedule) {
      schedule_rescan(50);
    }
  }

  void rescan_devices() {
    const bool do_devices = pending_device_rescan_;
    const bool do_battery = pending_battery_refresh_ || do_devices;
    pending_device_rescan_ = false;
    pending_battery_refresh_ = false;

    if (!do_devices && !do_battery) return;

    if (!do_devices) {
      for (auto& [id, dev] : devices_) {
        refresh_battery(id, dev);
      }
      return;
    }

    DIR* dir = opendir("/dev/input");
    if (!dir) return;

    std::map<std::string, NodeIdentity> present;
    while (struct dirent* ent = readdir(dir)) {
      std::string_view name(ent->d_name);
      if (!is_event_device_name(name)) continue;
      std::string dev_path = "/dev/input/" + std::string(name);
      struct stat st {};
      if (stat(dev_path.c_str(), &st) != 0) continue;
      present[std::string(name)] = NodeIdentity{st.st_dev, st.st_ino, st.st_rdev};
    }
    closedir(dir);

    std::vector<std::string> stale;
    for (const auto& [id, dev] : devices_) {
      auto it = present.find(id);
      if (it == present.end() || !(it->second == dev.node_id)) {
        stale.push_back(id);
        continue;
      }
      // Drop open fds if logind revoked uaccess or active seat ownership
      // (including when this user also belongs to the input group).
      std::string dev_path = "/dev/input/" + id;
      if (!device_accessible_for_active_seat(dev_path, seat_path_, my_uid_)) {
        stale.push_back(id);
      }
    }
    for (const auto& id : stale) {
      remove_device(id);
    }

    for (auto it = rejected_nodes_.begin(); it != rejected_nodes_.end();) {
      auto p = present.find(it->first);
      if (p == present.end() || !(p->second == it->second)) {
        it = rejected_nodes_.erase(it);
      } else {
        ++it;
      }
    }

    for (const auto& [id, node_id] : present) {
      if (auto it = devices_.find(id); it != devices_.end()) {
        refresh_battery(id, it->second);
        continue;
      }

      if (auto rej = rejected_nodes_.find(id);
          rej != rejected_nodes_.end() && rej->second == node_id) {
        continue;
      }

      std::string dev_path = "/dev/input/" + id;
      if (!device_accessible_for_active_seat(dev_path, seat_path_, my_uid_)) {
        continue;
      }

      OpenDevice dev;
      const auto res = probe_gamepad(id, node_id, dev);
      if (res == ProbeResult::kGamepad) {
        const uint64_t token = next_device_token_++;
        dev.token = token;
        if (add_epoll(dev.fd.get(), token)) {
          token_to_id_[token] = id;
          devices_.emplace(id, std::move(dev));
        }
      } else if (res == ProbeResult::kNotGamepad) {
        rejected_nodes_[id] = node_id;
      }
    }
  }

  static void refresh_battery(const std::string& id, OpenDevice& dev) {
    if (auto batt = read_controller_battery(id)) {
      dev.state.battery = batt->capacity;
      dev.state.battery_status = batt->status;
    } else {
      dev.state.battery = std::nullopt;
      dev.state.battery_status.clear();
    }
  }

  void handle_input_token(uint64_t token, uint32_t epoll_events) {
    auto id_it = token_to_id_.find(token);
    if (id_it == token_to_id_.end()) {
      // Stale event from an fd closed earlier in this epoll_wait batch.
      return;
    }
    std::string id = id_it->second;
    auto dev_it = devices_.find(id);
    if (dev_it == devices_.end() || dev_it->second.token != token) {
      token_to_id_.erase(id_it);
      return;
    }

    if ((epoll_events & (EPOLLERR | EPOLLHUP)) != 0) {
      remove_device(id);
      pending_device_rescan_ = true;
      schedule_rescan(150);
      publish_state(false);
      return;
    }

    std::array<struct input_event, 32> events {};
    bool saw_activity = false;
    bool saw_guide_launch = false;
    bool disconnected = false;
    const int64_t now = monotonic_ms();

    while (true) {
      ssize_t n = read(dev_it->second.fd.get(), events.data(), sizeof(events));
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
      bool resynced = false;
      for (size_t i = 0; i < count; ++i) {
        const int64_t ev_ms = input_event_time_ms(events[i], now);
        const auto action = dev_it->second.input.on_event(events[i], ev_ms);
        if (action.activity) saw_activity = true;
        if (action.launch_guide) saw_guide_launch = true;
        if (action.need_resync) {
          // Discard remaining already-read events and drain the fd before
          // snapshotting EVIOCGKEY/EVIOCGABS so stale events do not overwrite
          // the resynced state.
          resync_open_device(dev_it->second);
          resynced = true;
          break;
        }
      }
      if (resynced) break;
    }

    if (disconnected) {
      remove_device(id);
      pending_device_rescan_ = true;
      schedule_rescan(150);
      publish_state(false);
      return;
    }

    if (saw_activity) {
      const bool became_active = activity_.on_activity(now);
      arm_timer_ms(grace_timer_fd_.get(), activity_.grace_ms());
      if (became_active) {
        publish_state(false);
      }
    }

    if (saw_guide_launch) {
      if (is_seat_active_for_uid(seat_path_, my_uid_) &&
          !is_steam_running(home_dir_) && debouncer_.allow(now)) {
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

    std::string payload =
        serialize_state_json(getpid(), activity_.active(), list);
    if (!force && !state_dirty_ && payload == last_written_) return;
    if (write_file_atomic(state_path_, payload)) {
      last_written_ = std::move(payload);
      state_dirty_ = false;
      publish_retries_ = 0;
    } else {
      state_dirty_ = true;
      if (publish_retries_ < 5) {
        ++publish_retries_;
        schedule_rescan(2000);
      }
    }
  }

  std::string state_path_;
  std::string seat_path_;
  std::string home_dir_;
  uid_t my_uid_ = 0;
  int input_wd_ = -1;
  int seat_wd_ = -1;
  ActivityController activity_;
  std::string last_written_;
  bool state_dirty_ = false;
  int publish_retries_ = 0;
  bool rescan_armed_ = false;
  bool pending_device_rescan_ = false;
  bool pending_battery_refresh_ = false;
  LaunchDebouncer debouncer_;
  uint64_t next_device_token_ = kFirstDeviceToken;

  UniqueFd epoll_fd_;
  UniqueFd sig_fd_;
  UniqueFd netlink_fd_;
  UniqueFd inotify_fd_;
  UniqueFd grace_timer_fd_;
  UniqueFd rescan_timer_fd_;

  std::map<std::string, OpenDevice> devices_;
  std::unordered_map<uint64_t, std::string> token_to_id_;
  std::unordered_map<std::string, NodeIdentity> rejected_nodes_;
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
  omarchy::gamepad::CliOptions opts;
  opts.state_path = omarchy::gamepad::default_state_path();

  std::string error;
  if (!omarchy::gamepad::parse_cli_args(argc, argv, opts, error)) {
    std::fprintf(stderr, "omarchy-gamepadd: %s\n", error.c_str());
    return 2;
  }
  if (opts.show_help) {
    std::printf(
        "Usage: omarchy-gamepadd [--state-file PATH] [--grace-seconds N]\n");
    return 0;
  }

  omarchy::gamepad::Daemon daemon(std::move(opts.state_path),
                                  opts.grace_seconds);
  return daemon.run();
}

#endif
