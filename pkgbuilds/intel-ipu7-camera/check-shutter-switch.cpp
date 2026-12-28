// Regression check for 0013: InputEventMonitor hands CameraDevice the privacy
// shutter as 0 = closed, 1 = open, while Linux reports SW_CAMERA_LENS_COVER as
// 1 = covered, 0 = uncovered. Runs the patched InputEventMonitor.cpp against a
// fake /dev/input switch device: both starting states, and live toggles.
#include <dirent.h>
#include <fcntl.h>
#include <linux/input.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

// The tag InputEventMonitor.cpp logs under; CameraLog.h needs it when first included.
#define LOG_TAG InputEventMonitor

#include "Errors.h"
#include "InputEventMonitor.h"
#include "iutils/CameraLog.h"

static uint32_t switchState;  // what EVIOCGSW reports
static std::vector<struct input_event> pendingEvents;
static struct dirent fakeEntry;
static bool entryServed;

static DIR* fakeOpendir(const char*) {
    entryServed = false;
    return reinterpret_cast<DIR*>(&fakeEntry);
}

static struct dirent* fakeReaddir(DIR*) {
    if (entryServed) return nullptr;
    entryServed = true;
    strcpy(fakeEntry.d_name, "event0");
    return &fakeEntry;
}

static int fakeClosedir(DIR*) { return 0; }
static int fakeOpen(const char*, int) { return 100; }
static int fakeClose(int) { return 0; }

static int fakeIoctl(int, unsigned long request, uint32_t* bits) {
    if (request == EVIOCGBIT(0, EV_MAX)) {
        bits[0] |= 1U << EV_SW;
    } else if (request == EVIOCGBIT(EV_SW, KEY_MAX)) {
        bits[0] |= (1U << SW_LID) | (1U << SW_CAMERA_LENS_COVER);
    } else if (request == EVIOCGSW(SW_MAX)) {
        bits[0] |= switchState;
    } else {
        return -1;
    }
    return 0;
}

static int fakePoll(struct pollfd*, nfds_t, int) { return pendingEvents.empty() ? 0 : 1; }

static ssize_t fakeRead(int, void* buffer, size_t size) {
    if (pendingEvents.empty() || size < sizeof(struct input_event)) return 0;
    memcpy(buffer, &pendingEvents.front(), sizeof(struct input_event));
    pendingEvents.erase(pendingEvents.begin());
    return sizeof(struct input_event);
}

#define opendir fakeOpendir
#define readdir fakeReaddir
#define closedir fakeClosedir
#define open fakeOpen
#define close fakeClose
#define ioctl fakeIoctl
#define poll fakePoll
#define read fakeRead
#include "src/core/InputEventMonitor.cpp"
#undef opendir
#undef readdir
#undef closedir
#undef open
#undef close
#undef ioctl
#undef poll
#undef read

using icamera::EventData;
using icamera::InputEventMonitor;

struct Recorder : public icamera::EventListener {
    std::vector<int> values;
    void handleEvent(EventData eventData) override {
        values.push_back(eventData.data.inputEvent.value);
    }
};

static void expect(bool ok, const char* what) {
    if (ok) return;
    fprintf(stderr, "FAIL: %s\n", what);
    exit(1);
}

static void lensCover(InputEventMonitor* monitor, int raw) {
    struct input_event event;
    memset(&event, 0, sizeof(event));
    event.type = EV_SW;
    event.code = SW_CAMERA_LENS_COVER;
    event.value = raw;
    pendingEvents.push_back(event);
    expect(monitor->check(), "check() keeps the monitor thread running");
}

int main() {
    // Starting states: CameraDevice::start() shows the dummy image on 0.
    switchState = 0;
    InputEventMonitor uncovered;
    expect(uncovered.configure(EV_SW, SW_CAMERA_LENS_COVER) == 0, "configure with the lens uncovered");
    expect(uncovered.getValue() == 1, "uncovered lens starts as shutter open");

    switchState = 1U << SW_CAMERA_LENS_COVER;
    InputEventMonitor covered;
    expect(covered.configure(EV_SW, SW_CAMERA_LENS_COVER) == 0, "configure with the lens covered");
    expect(covered.getValue() == 0, "covered lens starts as shutter closed");

    // Live events: cover, uncover again, then a repeat that must not notify.
    Recorder recorder;
    uncovered.registerListener(icamera::EVENT_INPUT_EVENT, &recorder);
    lensCover(&uncovered, 1);
    expect(recorder.values == std::vector<int>({0}), "covering notifies shutter closed");
    expect(uncovered.getValue() == 0, "covered lens reads as shutter closed");
    lensCover(&uncovered, 0);
    expect(recorder.values == std::vector<int>({0, 1}), "uncovering notifies shutter open");
    expect(uncovered.getValue() == 1, "uncovered lens reads as shutter open");
    lensCover(&uncovered, 0);
    expect(recorder.values.size() == 2, "a repeated value does not notify");
    uncovered.removeListener(icamera::EVENT_INPUT_EVENT, &recorder);

    // Any other switch keeps its raw value.
    switchState = 1U << SW_LID;
    InputEventMonitor lid;
    expect(lid.configure(EV_SW, SW_LID) == 0, "configure another switch");
    expect(lid.getValue() == 1, "another switch keeps its raw value");

    return 0;
}
