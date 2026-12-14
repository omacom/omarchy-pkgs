/* Native Bionic bridge for XRING O3 sensorhub via xr_sensor_hal.so.
 * Runs inside /run/loa-sensorhub chroot (same pattern as loa-thp-launcher).
 *
 * Modes:
 *   --list                  Print all sensors exposed by SensorsHal and exit.
 *   --run [orient|accel]    Stream event-driven sensor readings to stdout.
 */
#include <dlfcn.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define SENSOR_TYPE_ACCELEROMETER 1
#define SENSOR_TYPE_DEVICE_ORIENTATION 27

struct android_sensor_t {
    const char *name;
    const char *vendor;
    int32_t version;
    int32_t handle;
    int32_t type;
    float maxRange;
    float resolution;
    float power;
    int32_t minDelay;
    uint32_t fifoReservedEventCount;
    uint32_t fifoMaxEventCount;
    const char *stringType;
    const char *requiredPermission;
    int64_t maxDelay;
    uint64_t flags;
    void *reserved[2];
};

struct hidl_event_t {
    int64_t timestamp;
    int32_t sensorHandle;
    int32_t sensorType;
    union {
        struct {
            float x;
            float y;
            float z;
            uint8_t status;
        } vec3;
        float scalar;
        uint8_t raw[64];
    } u;
};

struct std_vector_event {
    const struct hidl_event_t *begin;
    const struct hidl_event_t *end;
    const struct hidl_event_t *cap;
};

struct hidl_return_void {
    uint8_t data[40];
};

struct scoped_wakelock {
    uint8_t data[32];
};

struct fake_hal_callback {
    void **vptr;
    uint64_t refbase[2];
};

typedef void (*fn_refbase_ctor)(void *self);
typedef void (*fn_refbase_extend)(void *self, int32_t lifetime);
typedef void (*fn_refbase_inc)(void *self, const void *id);
typedef void (*fn_wakelock_ctor)(void *self, void *ref_counter, bool locked);
typedef void *(*fn_get_subhal)(uint32_t *version);
typedef struct hidl_return_void (*fn_subhal_init)(void *subhal, void *const *sp_cb);
typedef void *(*fn_sensors_hal_inst)(void);
typedef int (*fn_get_sensors_list)(void *hal, const struct android_sensor_t **list);
typedef int (*fn_batch)(void *hal, int handle, int64_t period_ns, int64_t max_latency_ns);
typedef int (*fn_activate)(void *hal, int handle, int enabled);

static fn_wakelock_ctor g_wakelock_ctor = NULL;
static pthread_mutex_t g_out_lock = PTHREAD_MUTEX_INITIALIZER;
static volatile sig_atomic_t g_stop = 0;

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static struct scoped_wakelock my_create_scoped_wakelock(void *self, bool is_locked) {
    (void)self;
    (void)is_locked;
    struct scoped_wakelock w;
    memset(&w, 0, sizeof(w));
    if (g_wakelock_ctor) {
        g_wakelock_ctor(&w, NULL, false);
    }
    return w;
}

static void my_post_events(void *self, const struct std_vector_event *events, struct scoped_wakelock *wakelock) {
    (void)self;
    (void)wakelock;
    if (!events || !events->begin || events->end <= events->begin) {
        return;
    }
    pthread_mutex_lock(&g_out_lock);
    for (const struct hidl_event_t *e = events->begin; e < events->end; ++e) {
        if (e->sensorType == SENSOR_TYPE_DEVICE_ORIENTATION) {
            printf("ORIENT %.0f %lld\n", e->u.scalar, (long long)e->timestamp);
        } else if (e->sensorType == SENSOR_TYPE_ACCELEROMETER) {
            printf("ACCEL %.4f %.4f %.4f %lld\n",
                   e->u.vec3.x, e->u.vec3.y, e->u.vec3.z, (long long)e->timestamp);
        }
    }
    fflush(stdout);
    pthread_mutex_unlock(&g_out_lock);
}

static void *must_sym(void *h, const char *name) {
    dlerror();
    void *p = dlsym(h, name);
    const char *err = dlerror();
    if (!p || err) {
        fprintf(stderr, "dlsym(%s) failed: %s\n", name, err ? err : "null");
        exit(2);
    }
    return p;
}

int main(int argc, char **argv) {
    bool list_only = false;
    bool want_accel = false;
    bool want_orient = false;

    if (argc < 2) {
        fprintf(stderr, "usage: loa-sensorhub-bridge --list | --run [auto|orient|accel]\n");
        return 64;
    }
    if (!strcmp(argv[1], "--list")) {
        list_only = true;
    } else if (!strcmp(argv[1], "--run")) {
        const char *mode = (argc >= 3) ? argv[2] : "auto";
        if (!strcmp(mode, "auto")) {
            want_orient = true;
            want_accel = true;
        } else if (!strcmp(mode, "orient")) {
            want_orient = true;
        } else if (!strcmp(mode, "accel")) {
            want_accel = true;
        } else {
            fprintf(stderr, "unknown mode: %s\n", mode);
            return 64;
        }
    } else {
        fprintf(stderr, "usage: loa-sensorhub-bridge --list | --run [auto|orient|accel]\n");
        return 64;
    }

    void *h_utils = dlopen("/vendor/lib64/libutils.so", RTLD_NOW | RTLD_GLOBAL);
    if (!h_utils) h_utils = dlopen("/system/lib64/libutils.so", RTLD_NOW | RTLD_GLOBAL);
    if (!h_utils) {
        fprintf(stderr, "dlopen libutils.so failed: %s\n", dlerror());
        return 1;
    }
    void *h_wl = dlopen("/vendor/lib64/android.hardware.sensors@2.0-ScopedWakelock.so", RTLD_NOW | RTLD_GLOBAL);
    if (!h_wl) {
        fprintf(stderr, "dlopen ScopedWakelock.so failed: %s\n", dlerror());
        return 1;
    }
    void *h_hal = dlopen("/vendor/lib64/hw/xr_sensor_hal.so", RTLD_NOW | RTLD_LOCAL);
    if (!h_hal) {
        fprintf(stderr, "dlopen xr_sensor_hal.so failed: %s\n", dlerror());
        return 1;
    }

    fn_refbase_ctor refbase_ctor = (fn_refbase_ctor)must_sym(h_utils, "_ZN7android7RefBaseC2Ev");
    fn_refbase_extend refbase_extend = (fn_refbase_extend)dlsym(h_utils, "_ZN7android7RefBase20extendObjectLifetimeEi");
    fn_refbase_inc refbase_inc = (fn_refbase_inc)must_sym(h_utils, "_ZNK7android7RefBase9incStrongEPKv");
    g_wakelock_ctor = (fn_wakelock_ctor)must_sym(
        h_wl, "_ZN7android8hardware7sensors4V2_014implementation14ScopedWakelockC1EPNS3_25IScopedWakelockRefCounterEb");

    fn_get_subhal get_subhal = (fn_get_subhal)must_sym(h_hal, "sensorsHalGetSubHal_2_1");
    fn_subhal_init subhal_init = (fn_subhal_init)must_sym(
        h_hal, "_ZN7android8hardware7sensors4V2_16subhal14implementation15SensorsHwSubHal10initializeERKNS_2spINS2_14implementation17IHalProxyCallbackEEE");
    fn_sensors_hal_inst hal_inst = (fn_sensors_hal_inst)must_sym(h_hal, "_ZN10SensorsHal11getInstanceEv");
    fn_get_sensors_list get_list = (fn_get_sensors_list)must_sym(h_hal, "_ZN10SensorsHal14getSensorsListEPPK8sensor_t");
    fn_batch hal_batch = (fn_batch)must_sym(h_hal, "_ZN10SensorsHal5batchEill");
    fn_activate hal_activate = (fn_activate)must_sym(h_hal, "_ZN10SensorsHal8activateEii");

    static void *vtable_buf[32];
    memset(vtable_buf, 0, sizeof(vtable_buf));
    vtable_buf[0] = (void *)(ptrdiff_t)offsetof(struct fake_hal_callback, refbase);
    vtable_buf[1] = NULL;
    vtable_buf[2] = NULL;
    void **vptr = &vtable_buf[3];
    vptr[16] = (void *)my_post_events;
    vptr[17] = (void *)my_create_scoped_wakelock;

    struct fake_hal_callback *cb = (struct fake_hal_callback *)calloc(1, sizeof(struct fake_hal_callback));
    if (!cb) return 1;
    cb->vptr = vptr;
    refbase_ctor(cb->refbase);
    if (refbase_extend) refbase_extend(cb->refbase, 1);
    refbase_inc(cb->refbase, cb);

    uint32_t ver = 0;
    void *subhal = get_subhal(&ver);
    if (!subhal) {
        fprintf(stderr, "sensorsHalGetSubHal_2_1 returned null\n");
        return 1;
    }
    void *sp_cb = cb;
    (void)subhal_init(subhal, &sp_cb);

    void *hal = hal_inst();
    if (!hal) {
        fprintf(stderr, "SensorsHal::getInstance returned null\n");
        return 1;
    }

    const struct android_sensor_t *sensors = NULL;
    int count = get_list(hal, &sensors);
    if (count <= 0 || !sensors) {
        fprintf(stderr, "getSensorsList returned %d\n", count);
        return 1;
    }

    int orient_handle = -1;
    int accel_handle = -1;
    for (int i = 0; i < count; ++i) {
        const struct android_sensor_t *s = &sensors[i];
        if (list_only) {
            printf("SENSOR handle=%d type=%d minDelay=%d name=%s stringType=%s\n",
                   s->handle, s->type, s->minDelay,
                   s->name ? s->name : "", s->stringType ? s->stringType : "");
        }
        if (s->type == SENSOR_TYPE_DEVICE_ORIENTATION && orient_handle < 0) {
            orient_handle = s->handle;
        }
        if (s->type == SENSOR_TYPE_ACCELEROMETER && accel_handle < 0) {
            accel_handle = s->handle;
        }
    }

    if (list_only) {
        return 0;
    }

    int active_handle = -1;
    int active_type = -1;
    int64_t period_ns = 0;

    if (want_orient && orient_handle >= 0 && !want_accel) {
        active_handle = orient_handle;
        active_type = SENSOR_TYPE_DEVICE_ORIENTATION;
        period_ns = 0;
    } else if (want_orient && orient_handle >= 0) {
        /* Prefer on-change DEVICE_ORIENTATION if available, else fall back to ACCELEROMETER. */
        active_handle = orient_handle;
        active_type = SENSOR_TYPE_DEVICE_ORIENTATION;
        period_ns = 0;
    } else if (want_accel && accel_handle >= 0) {
        active_handle = accel_handle;
        active_type = SENSOR_TYPE_ACCELEROMETER;
        period_ns = 200000000LL; /* 200 ms = 5 Hz */
    }

    if (active_handle < 0) {
        fprintf(stderr, "no suitable orientation/accelerometer sensor found (orient=%d accel=%d)\n",
                orient_handle, accel_handle);
        return 3;
    }

    fprintf(stderr, "activating sensor handle=%d type=%d period_ns=%lld\n",
            active_handle, active_type, (long long)period_ns);
    int rc_b = hal_batch(hal, active_handle, period_ns, 0);
    int rc_a = hal_activate(hal, active_handle, 1);
    if (rc_a != 0) {
        fprintf(stderr, "activate failed: batch=%d activate=%d\n", rc_b, rc_a);
        return 4;
    }
    printf("READY type=%d handle=%d\n", active_type, active_handle);
    fflush(stdout);

    sigset_t mask, oldmask, waitmask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGINT);
    sigaddset(&mask, SIGTERM);
    sigprocmask(SIG_BLOCK, &mask, &oldmask);
    waitmask = oldmask;
    sigdelset(&waitmask, SIGINT);
    sigdelset(&waitmask, SIGTERM);

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);

    while (!g_stop) {
        sigsuspend(&waitmask);
    }
    sigprocmask(SIG_SETMASK, &oldmask, NULL);

    hal_activate(hal, active_handle, 0);
    return 0;
}
