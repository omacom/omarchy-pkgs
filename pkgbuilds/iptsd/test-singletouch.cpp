// Feeds TouchDevice contact frames and checks the state it reports to the
// kernel after each one: a touchpad never reports "no finger" while a finger
// is down, and a click is only released by a button report.

#include <common/types.hpp>

#include <linux/input-event-codes.h>
#include <linux/input.h>

#include <iostream>
#include <map>
#include <string>
#include <utility>
#include <vector>

// Stands in for the uinput device and keeps the state of the keys and slots.
#define IPTSD_APPS_DAEMON_UINPUT_DEVICE_HPP
namespace iptsd::apps::daemon {
struct State {
	std::map<int, int> keys;
	std::map<int, int> slots;
	int slot = 0;
	int click_edges = 0;
	int empty_with_finger = 0;
} g_state;

class UinputDevice {
public:
	template <class... Args> void set_name(Args &&...) {}
	template <class... Args> void set_vendor(Args &&...) {}
	template <class... Args> void set_product(Args &&...) {}
	template <class... Args> void set_evbit(Args &&...) {}
	template <class... Args> void set_keybit(Args &&...) {}
	template <class... Args> void set_propbit(Args &&...) {}
	template <class... Args> void set_absinfo(Args &&...) {}
	void create() {}

	void emit(const u16 type, const u16 code, const i32 value) const
	{
		State &s = g_state;
		if (type == EV_KEY) {
			if (code == BTN_LEFT && s.keys[code] != value)
				s.click_edges++;
			s.keys[code] = value;
		} else if (type == EV_ABS && code == ABS_MT_SLOT) {
			s.slot = value;
		} else if (type == EV_ABS && code == ABS_MT_TRACKING_ID) {
			if (value < 0)
				s.slots.erase(s.slot);
			else
				s.slots[s.slot] = value;
		} else if (type == EV_SYN) {
			if (!s.slots.empty() && s.keys[BTN_TOUCH] == 0)
				s.empty_with_finger++;
		}
	}
};
} // namespace iptsd::apps::daemon

#include <apps/daemon/touch.hpp>

using namespace iptsd;
using C = contacts::Contact<f64>;

static C contact(const usize index, const f64 y, const bool stable = true)
{
	C c {};
	c.mean = Vector2<f64> {0.4 + 0.2 * static_cast<f64>(index), y};
	c.size = Vector2<f64> {0.05, 0.05};
	c.normalized = true;
	c.index = index;
	c.stable = stable;
	c.valid = true;
	return c;
}

static int failures = 0;

static void check(const bool ok, const std::string &what)
{
	std::cout << (ok ? "ok - " : "not ok - ") << what << '\n';
	failures += ok ? 0 : 1;
}

int main()
{
	core::Config config {};
	config.width = 12;
	config.height = 8;

	core::DeviceInfo info {};
	info.type = decltype(info.type)::Touchpad;

	const auto run = [&](const std::vector<std::vector<C>> &frames, const bool press) {
		apps::daemon::g_state = {};
		apps::daemon::TouchDevice device {config, info};
		ipts::samples::Button button {};
		for (const auto &frame : frames) {
			device.update(frame);
			button.active = press && !frame.empty();
			device.update(button);
		}
		return apps::daemon::g_state;
	};

	auto s = run({{contact(0, .5), contact(1, .5)}, {contact(0, .4), contact(1, .4)},
	              {contact(1, .3)}, {contact(1, .3)}, {}}, false);
	check(s.empty_with_finger == 0, "the second finger of a scroll may lift a frame later");
	check(s.slots.empty() && s.keys[BTN_TOUCH] == 0, "all fingers lift in the end");

	s = run({{contact(0, .5), contact(1, .5)}, {contact(0, .4, false), contact(1, .4)},
	         {contact(0, .3), contact(1, .3)}, {}}, false);
	check(s.empty_with_finger == 0, "an unstable frame does not interrupt a scroll");

	s = run({{contact(0, .5)}, {contact(0, .5, false)}, {contact(0, .5)}, {}}, true);
	check(s.click_edges == 2, "one press is one click");

	return failures == 0 ? 0 : 1;
}
