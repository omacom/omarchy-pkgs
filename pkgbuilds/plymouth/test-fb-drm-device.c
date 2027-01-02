/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Regression test:
 * - fb_device_has_drm_device() matches *drmfb without racing udev enumeration,
 *   falls back to fbdev when a sibling DRM card (even if uninitialized)
 *   failed ply_renderer_open() without affecting unrelated cards, rescans
 *   SUBSYSTEM_FRAME_BUFFER if a DRM card fails after DeviceTimeout so a
 *   previously skipped sibling *drmfb is retried immediately, and retires
 *   that sibling fallback fbdev once the DRM card recovers on a later open.
 * - local_console_renderer tracks VT ownership so retiring a console-owning
 *   simpledrm or fallback fbdev renderer transfers local_console_terminal to
 *   its replacement even when another renderer is already open.
 * - create_devices_for_terminal_and_renderer_type() defers freeing simpledrm
 *   until a replacement DRM renderer succeeds ply_renderer_open(). */
#include "config.h"
#include <assert.h>
#include <libudev.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ply-device-manager.h"
#include "ply-keyboard.h"
#include "ply-renderer.h"
#include "ply-terminal.h"
#include "ply-text-display.h"

#define udev_device_get_sysattr_value mock_udev_device_get_sysattr_value
#define udev_device_get_parent mock_udev_device_get_parent
#define udev_device_get_driver mock_udev_device_get_driver
#define udev_device_get_syspath mock_udev_device_get_syspath
#define udev_device_get_sysname mock_udev_device_get_sysname
#define udev_device_get_subsystem mock_udev_device_get_subsystem
#define udev_device_get_is_initialized mock_udev_device_get_is_initialized
#define udev_device_get_property_value mock_udev_device_get_property_value
#define udev_device_new_from_syspath mock_udev_device_new_from_syspath
#define udev_device_get_devnode mock_udev_device_get_devnode
#define udev_device_unref mock_udev_device_unref
#define udev_enumerate_new mock_udev_enumerate_new
#define udev_enumerate_add_match_is_initialized mock_udev_enumerate_add_match_is_initialized
#define udev_enumerate_add_match_parent mock_udev_enumerate_add_match_parent
#define udev_enumerate_add_match_subsystem mock_udev_enumerate_add_match_subsystem
#define udev_enumerate_add_match_property mock_udev_enumerate_add_match_property
#define udev_enumerate_scan_devices mock_udev_enumerate_scan_devices
#define udev_enumerate_get_list_entry mock_udev_enumerate_get_list_entry
#define udev_enumerate_unref mock_udev_enumerate_unref
#define udev_list_entry_get_name mock_udev_list_entry_get_name
#define udev_list_entry_get_next mock_udev_list_entry_get_next

#define ply_renderer_new mock_ply_renderer_new
#define ply_renderer_open mock_ply_renderer_open
#define ply_renderer_free mock_ply_renderer_free
#define ply_renderer_close mock_ply_renderer_close
#define ply_renderer_activate mock_ply_renderer_activate
#define ply_renderer_deactivate mock_ply_renderer_deactivate
#define ply_renderer_get_type mock_ply_renderer_get_type
#define ply_renderer_get_device_name mock_ply_renderer_get_device_name
#define ply_renderer_get_heads mock_ply_renderer_get_heads
#define ply_renderer_add_input_device mock_ply_renderer_add_input_device
#define ply_keyboard_new_for_renderer mock_ply_keyboard_new_for_renderer
#define ply_keyboard_get_renderer mock_ply_keyboard_get_renderer
#define ply_keyboard_free mock_ply_keyboard_free
#define ply_keyboard_watch_for_input mock_ply_keyboard_watch_for_input
#define ply_terminal_is_vt mock_ply_terminal_is_vt
#define ply_terminal_get_name mock_ply_terminal_get_name
#define ply_terminal_is_open mock_ply_terminal_is_open
#define ply_terminal_refresh_geometry mock_ply_terminal_refresh_geometry
#define ply_text_display_new mock_ply_text_display_new
#define ply_text_display_get_terminal mock_ply_text_display_get_terminal

typedef struct
{
        ply_renderer_type_t type;
        char               *device_path;
        ply_terminal_t     *terminal;
        ply_list_t         *heads;
        bool                opened;
        bool                activated;
        bool                deactivated;
        bool                closed;
        bool                freed;
} mock_renderer_t;

typedef struct
{
        ply_renderer_t *renderer;
        bool            watched;
} mock_keyboard_t;

static const char *mock_fb_name;
static const char *mock_drm_syspath;
static const char *mock_drm_devnode;
static const char *mock_drm1_syspath;
static const char *mock_drm1_devnode;
static const char *mock_fb1_syspath;
static const char *mock_render_syspath;
static const char *mock_render_devnode;
static const char *mock_dev_syspath;
static const char *mock_parent_driver;
static const char *mock_enum_subsystem;
static int mock_udev_scans;
static int mock_fb_subsystem_scans;
static int mock_init_match_calls;
static int mock_id_path_match_calls;
static struct udev_device *mock_enum_parent;

static struct udev_device *mock_fb0_dev = (struct udev_device *) (uintptr_t) 0x5555;
static struct udev_device *mock_fb1_dev = (struct udev_device *) (uintptr_t) 0x5556;
static struct udev_device *mock_parent0_dev = (struct udev_device *) (uintptr_t) 0x1111;
static struct udev_device *mock_parent1_dev = (struct udev_device *) (uintptr_t) 0x1112;
static struct udev_device *mock_card0_dev = (struct udev_device *) (uintptr_t) 0x2222;
static struct udev_device *mock_card1_dev = (struct udev_device *) (uintptr_t) 0x2224;
static struct udev_device *mock_render_dev = (struct udev_device *) (uintptr_t) 0x2223;
static struct udev_enumerate *mock_enum_obj = (struct udev_enumerate *) (uintptr_t) 0x3333;
static struct udev_list_entry *mock_render_entry_obj = (struct udev_list_entry *) (uintptr_t) 0x4443;
static struct udev_list_entry *mock_card0_entry_obj = (struct udev_list_entry *) (uintptr_t) 0x4444;
static struct udev_list_entry *mock_card1_entry_obj = (struct udev_list_entry *) (uintptr_t) 0x4445;
static struct udev_list_entry *mock_fb1_entry_obj = (struct udev_list_entry *) (uintptr_t) 0x4446;

static mock_renderer_t *mock_simpledrm_slot;
static mock_renderer_t *mock_fb0_slot;
static mock_renderer_t *mock_last_opened_renderer;
static bool mock_simpledrm_alive_at_card2_open;
static bool mock_fb0_alive_at_card3_open;
static bool mock_card3_should_open;
static int mock_freed_keyboards;

static const char *
mock_udev_device_get_sysattr_value (struct udev_device *dev, const char *attr)
{
        (void) dev;
        if (strcmp (attr, "name") == 0)
                return mock_fb_name;
        return NULL;
}

static struct udev_device *
mock_udev_device_get_parent (struct udev_device *dev)
{
        if (dev == mock_fb1_dev || dev == mock_card1_dev)
                return mock_parent1_dev;
        return mock_parent0_dev;
}

static const char *
mock_udev_device_get_driver (struct udev_device *dev)
{
        if (dev == mock_parent1_dev)
                return "apple-drm";
        assert (dev == mock_parent0_dev);
        return mock_parent_driver;
}

static const char *
mock_udev_device_get_syspath (struct udev_device *dev)
{
        if (dev == mock_card1_dev && mock_drm1_syspath != NULL)
                return mock_drm1_syspath;
        if (dev == mock_fb1_dev && mock_fb1_syspath != NULL)
                return mock_fb1_syspath;
        return mock_dev_syspath;
}

static const char *
mock_udev_device_get_sysname (struct udev_device *dev)
{
        if (dev == mock_fb0_dev)
                return "fb0";
        if (dev == mock_fb1_dev)
                return "fb1";
        if (dev == mock_card1_dev)
                return "card1";
        if (dev == mock_render_dev)
                return "renderD128";
        return "card0";
}

static const char *
mock_udev_device_get_subsystem (struct udev_device *dev)
{
        if (dev == mock_fb0_dev || dev == mock_fb1_dev)
                return "graphics";
        return "drm";
}

static int
mock_udev_device_get_is_initialized (struct udev_device *dev)
{
        (void) dev;
        return 1;
}

static const char *
mock_udev_device_get_property_value (struct udev_device *dev, const char *key)
{
        (void) dev;
        if (strcmp (key, "ID_PATH") == 0)
                return "platform-spi0";
        return NULL;
}

static struct udev_device *
mock_udev_device_new_from_syspath (struct udev *udev, const char *syspath)
{
        (void) udev;
        if (mock_fb1_syspath != NULL && strcmp (syspath, mock_fb1_syspath) == 0)
                return mock_fb1_dev;
        if (mock_render_syspath != NULL && strcmp (syspath, mock_render_syspath) == 0)
                return mock_render_dev;
        if (mock_drm1_syspath != NULL && strcmp (syspath, mock_drm1_syspath) == 0)
                return mock_card1_dev;
        assert (mock_drm_syspath != NULL && strcmp (syspath, mock_drm_syspath) == 0);
        return mock_card0_dev;
}

static const char *
mock_udev_device_get_devnode (struct udev_device *dev)
{
        if (dev == mock_fb0_dev)
                return "/dev/fb0";
        if (dev == mock_fb1_dev)
                return "/dev/fb1";
        if (dev == mock_render_dev)
                return mock_render_devnode;
        if (dev == mock_card1_dev)
                return mock_drm1_devnode;
        assert (dev == mock_card0_dev);
        return mock_drm_devnode;
}

static struct udev_device *
mock_udev_device_unref (struct udev_device *dev)
{
        (void) dev;
        return NULL;
}

static struct udev_enumerate *
mock_udev_enumerate_new (struct udev *udev)
{
        (void) udev;
        mock_enum_parent = NULL;
        mock_enum_subsystem = NULL;
        return mock_enum_obj;
}

static int
mock_udev_enumerate_add_match_is_initialized (struct udev_enumerate *e)
{
        (void) e;
        mock_init_match_calls++;
        return 0;
}

static int
mock_udev_enumerate_add_match_parent (struct udev_enumerate *e, struct udev_device *p)
{
        (void) e;
        mock_enum_parent = p;
        return 0;
}

static int
mock_udev_enumerate_add_match_subsystem (struct udev_enumerate *e, const char *s)
{
        (void) e;
        mock_enum_subsystem = s;
        return 0;
}

static int
mock_udev_enumerate_add_match_property (struct udev_enumerate *e, const char *k, const char *v)
{
        (void) e; (void) k; (void) v;
        if (strcmp (k, "ID_PATH") == 0)
                mock_id_path_match_calls++;
        return 0;
}

static int
mock_udev_enumerate_scan_devices (struct udev_enumerate *e)
{
        (void) e;
        mock_udev_scans++;
        if (mock_enum_subsystem != NULL && strcmp (mock_enum_subsystem, "graphics") == 0)
                mock_fb_subsystem_scans++;
        return 0;
}

static struct udev_list_entry *
mock_udev_enumerate_get_list_entry (struct udev_enumerate *e)
{
        (void) e;
        if (mock_enum_subsystem != NULL && strcmp (mock_enum_subsystem, "graphics") == 0)
                return mock_fb1_syspath != NULL ? mock_fb1_entry_obj : NULL;
        if (mock_enum_parent == mock_parent1_dev)
                return mock_drm1_syspath != NULL ? mock_card1_entry_obj : NULL;
        if (mock_render_syspath != NULL)
                return mock_render_entry_obj;
        return mock_drm_syspath != NULL ? mock_card0_entry_obj : NULL;
}

static struct udev_enumerate *
mock_udev_enumerate_unref (struct udev_enumerate *e)
{
        (void) e;
        return NULL;
}

static const char *
mock_udev_list_entry_get_name (struct udev_list_entry *entry)
{
        if (entry == mock_fb1_entry_obj)
                return mock_fb1_syspath;
        if (entry == mock_render_entry_obj)
                return mock_render_syspath;
        if (entry == mock_card1_entry_obj)
                return mock_drm1_syspath;
        assert (entry == mock_card0_entry_obj);
        return mock_drm_syspath;
}

static struct udev_list_entry *
mock_udev_list_entry_get_next (struct udev_list_entry *entry)
{
        if (entry == mock_render_entry_obj)
                return mock_drm_syspath != NULL ? mock_card0_entry_obj : NULL;
        return NULL;
}

static ply_renderer_t *
mock_ply_renderer_new (ply_renderer_type_t renderer_type,
                       const char         *device_name,
                       ply_terminal_t     *terminal,
                       ply_terminal_t     *local_console_terminal)
{
        mock_renderer_t *r = calloc (1, sizeof(*r));

        (void) local_console_terminal;
        assert (r != NULL);
        r->type = renderer_type;
        r->device_path = device_name != NULL ? strdup (device_name) : NULL;
        r->terminal = terminal;
        r->heads = ply_list_new ();
        if (renderer_type == PLY_RENDERER_TYPE_SIMPLEDRM)
                mock_simpledrm_slot = r;
        else if (device_name != NULL && strcmp (device_name, "/dev/fb0") == 0)
                mock_fb0_slot = r;
        return (ply_renderer_t *) r;
}

static bool
mock_ply_renderer_open (ply_renderer_t *renderer, bool force)
{
        mock_renderer_t *r = (mock_renderer_t *) renderer;

        (void) force;
        /* Render-only GPU/vgem card (zero connectors): fails ply_renderer_open(). */
        if (r->device_path != NULL && strcmp (r->device_path, "/dev/dri/card1") == 0)
                return false;

        if (r->device_path != NULL && strcmp (r->device_path, "/dev/dri/card2") == 0) {
                mock_simpledrm_alive_at_card2_open =
                        mock_simpledrm_slot != NULL &&
                        !mock_simpledrm_slot->closed &&
                        !mock_simpledrm_slot->freed;
                mock_last_opened_renderer = r;
        }

        if (r->device_path != NULL && strcmp (r->device_path, "/dev/dri/card3") == 0) {
                if (!mock_card3_should_open)
                        return false;
                mock_fb0_alive_at_card3_open =
                        mock_fb0_slot != NULL &&
                        !mock_fb0_slot->closed &&
                        !mock_fb0_slot->freed;
                mock_last_opened_renderer = r;
        }

        r->opened = true;
        return true;
}

static void
mock_ply_renderer_close (ply_renderer_t *renderer)
{
        mock_renderer_t *r = (mock_renderer_t *) renderer;
        r->closed = true;
}

static void
mock_ply_renderer_free (ply_renderer_t *renderer)
{
        mock_renderer_t *r = (mock_renderer_t *) renderer;

        if (r == NULL)
                return;
        r->freed = true;
        ply_list_free (r->heads);
        free (r->device_path);
        if (r != mock_simpledrm_slot && r != mock_fb0_slot)
                free (r);
}

static void
mock_ply_renderer_activate (ply_renderer_t *renderer)
{
        ((mock_renderer_t *) renderer)->activated = true;
}

static void
mock_ply_renderer_deactivate (ply_renderer_t *renderer)
{
        ((mock_renderer_t *) renderer)->deactivated = true;
}

static ply_renderer_type_t
mock_ply_renderer_get_type (ply_renderer_t *renderer)
{
        return ((mock_renderer_t *) renderer)->type;
}

static const char *
mock_ply_renderer_get_device_name (ply_renderer_t *renderer)
{
        return ((mock_renderer_t *) renderer)->device_path;
}

static ply_list_t *
mock_ply_renderer_get_heads (ply_renderer_t *renderer)
{
        return ((mock_renderer_t *) renderer)->heads;
}

static void
mock_ply_renderer_add_input_device (ply_renderer_t     *renderer,
                                    ply_input_device_t *input_device)
{
        (void) renderer;
        (void) input_device;
}

static ply_keyboard_t *
mock_ply_keyboard_new_for_renderer (ply_renderer_t *renderer)
{
        mock_keyboard_t *k = calloc (1, sizeof(*k));
        assert (k != NULL);
        k->renderer = renderer;
        return (ply_keyboard_t *) k;
}

static ply_renderer_t *
mock_ply_keyboard_get_renderer (ply_keyboard_t *keyboard)
{
        return ((mock_keyboard_t *) keyboard)->renderer;
}

static void
mock_ply_keyboard_free (ply_keyboard_t *keyboard)
{
        mock_freed_keyboards++;
        free (keyboard);
}

static void
mock_ply_keyboard_watch_for_input (ply_keyboard_t *keyboard)
{
        ((mock_keyboard_t *) keyboard)->watched = true;
}

static bool
mock_ply_terminal_is_vt (ply_terminal_t *terminal)
{
        return terminal != NULL;
}

static const char *
mock_ply_terminal_get_name (ply_terminal_t *terminal)
{
        (void) terminal;
        return "/dev/tty1";
}

static bool
mock_ply_terminal_is_open (ply_terminal_t *terminal)
{
        (void) terminal;
        return true;
}

static void
mock_ply_terminal_refresh_geometry (ply_terminal_t *terminal)
{
        (void) terminal;
}

static ply_text_display_t *
mock_ply_text_display_new (ply_terminal_t *terminal)
{
        return (ply_text_display_t *) terminal;
}

static ply_terminal_t *
mock_ply_text_display_get_terminal (ply_text_display_t *display)
{
        return (ply_terminal_t *) display;
}

#include "src/libply-splash-core/ply-device-manager.c"

int main (void)
{
        ply_device_manager_t manager = { 0 };
        ply_terminal_t *fake_vt = (ply_terminal_t *) (uintptr_t) 0x7777;
        mock_renderer_t *card2;
        mock_renderer_t *card3;
        mock_keyboard_t *card2_kbd;

        manager.renderers = ply_hashtable_new (ply_hashtable_string_hash,
                                               ply_hashtable_string_compare);
        manager.failed_drm_devices = ply_hashtable_new (ply_hashtable_string_hash,
                                                        ply_hashtable_string_compare);
        manager.input_devices = ply_hashtable_new (ply_hashtable_string_hash,
                                                   ply_hashtable_string_compare);
        manager.keyboards = ply_list_new ();
        manager.pixel_displays = ply_list_new ();
        manager.text_displays = ply_list_new ();
        manager.local_console_terminal = fake_vt;
        manager.renderers_activated = true;
        manager.keyboards_activated = true;

        /* 1. DRM-emulated *drmfb device recognized immediately without racing udev. */
        mock_fb_name = "appledrmfb";
        mock_drm_syspath = NULL;
        mock_drm_devnode = NULL;
        mock_drm1_syspath = NULL;
        mock_drm1_devnode = NULL;
        mock_render_syspath = NULL;
        mock_render_devnode = NULL;
        mock_udev_scans = 0;
        mock_init_match_calls = 0;
        mock_id_path_match_calls = 0;
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == true);
        assert (mock_udev_scans == 0);

        mock_fb_name = "simpledrmdrmfb";
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == true);
        assert (mock_udev_scans == 0);

        /* 2. Truncated 16-byte fb_fix_screeninfo.id (panel-mipi-dbid): falls back
         * to initialized + ID_PATH udev lookup and recognizes the in-use DRM renderer. */
        mock_fb_name = "panel-mipi-dbid";
        mock_drm_syspath = "/sys/devices/platform/spi0/drm/card0";
        mock_drm_devnode = "/dev/dri/card0";
        ply_hashtable_insert (manager.renderers, (void *) "/dev/dri/card0", (void *) (uintptr_t) 0x9999);
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == true);
        assert (mock_udev_scans == 1);
        assert (mock_init_match_calls == 1);
        assert (mock_id_path_match_calls == 1);

        /* 3. Truncated name without an active DRM renderer returns false. */
        ply_hashtable_remove (manager.renderers, (void *) "/dev/dri/card0");
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);
        assert (mock_udev_scans == 2);
        assert (mock_init_match_calls == 2);
        assert (mock_id_path_match_calls == 2);

        /* 4. *drmfb falls back to /dev/fb0 when its sibling DRM card failed
         * ply_renderer_open() (skipping initialized/ID_PATH filters so an
         * uninitialized failed card still matches, and skipping renderD* nodes),
         * while an unrelated active card1 on another parent stays unaffected. */
        mark_drm_device_failed (&manager, "/dev/dri/card0");
        ply_hashtable_insert (manager.renderers, (void *) "/dev/dri/card1", (void *) (uintptr_t) 0x999a);
        mock_fb_name = "appledrmfb";
        mock_render_syspath = "/sys/devices/platform/soc0/drm/renderD128";
        mock_render_devnode = "/dev/dri/renderD128";
        mock_drm_syspath = "/sys/devices/platform/soc0/drm/card0";
        mock_drm_devnode = "/dev/dri/card0";
        mock_drm1_syspath = "/sys/devices/platform/soc1/drm/card1";
        mock_drm1_devnode = "/dev/dri/card1";
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);
        assert (mock_udev_scans == 3);
        assert (mock_init_match_calls == 2);
        assert (mock_id_path_match_calls == 2);

        assert (fb_device_has_drm_device (&manager, mock_fb1_dev) == true);
        assert (mock_udev_scans == 4);
        assert (mock_init_match_calls == 2);
        assert (mock_id_path_match_calls == 2);
        ply_hashtable_remove (manager.renderers, (void *) "/dev/dri/card1");

        /* Removing/recovering card0 clears failed state and restores fast path. */
        free_devices_from_device_path (&manager, "/dev/dri/card0", true);
        mock_render_syspath = NULL;
        mock_render_devnode = NULL;
        mock_drm_syspath = NULL;
        mock_drm_devnode = NULL;
        mock_drm1_syspath = NULL;
        mock_drm1_devnode = NULL;
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == true);
        assert (mock_udev_scans == 4);

        /* 5. Plain fbdev or NULL sysfs name without DRM match returns false. */
        mock_fb_name = "efifb";
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);
        mock_fb_name = NULL;
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);

        /* 6. udev_device_is_simpledrm recognizes both x86 simple-framebuffer.0
         * and Device Tree simple-framebuffer parents (e.g. Apple Silicon) while
         * leaving native apple-drm as PLY_RENDERER_TYPE_DRM and preserving
         * verify_drm_device() policy for DT simpledrm. */
        mock_dev_syspath = "/sys/devices/platform/simple-framebuffer.0/drm/card0";
        mock_parent_driver = "simple-framebuffer";
        assert (udev_device_is_simpledrm (mock_fb0_dev) == true);

        mock_dev_syspath = "/sys/devices/platform/chosen/chosen:framebuffer/drm/card0";
        mock_parent_driver = "simple-framebuffer";
        assert (udev_device_is_simpledrm (mock_fb0_dev) == true);
        assert (verify_drm_device (&manager, mock_fb0_dev) == true);

        mock_dev_syspath = "/sys/devices/platform/soc/soc:display-subsystem/drm/card1";
        mock_parent_driver = "apple-drm";
        assert (udev_device_is_simpledrm (mock_fb0_dev) == false);

        /* 7. Render-only DRM card (card1 open failure) must NOT tear down active
         * simpledrm (card0) or drop local_console_managed; once real display card2
         * opens, simpledrm is freed after open and card2 inherits local_console_terminal. */
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card0",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_SIMPLEDRM) == true);
        assert (mock_simpledrm_slot != NULL);
        assert (mock_simpledrm_slot->terminal == fake_vt);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card0") == mock_simpledrm_slot);
        assert (manager.local_console_managed == true);
        assert (manager.local_console_is_text == false);
        assert (ply_list_get_length (manager.keyboards) == 1);

        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card1",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_DRM) == false);
        assert (!mock_simpledrm_slot->deactivated);
        assert (!mock_simpledrm_slot->closed);
        assert (!mock_simpledrm_slot->freed);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card0") == mock_simpledrm_slot);
        assert (manager.local_console_managed == true);
        assert (ply_list_get_length (manager.keyboards) == 1);
        assert (mock_freed_keyboards == 0);

        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card2",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_DRM) == true);
        assert (mock_simpledrm_alive_at_card2_open == true);
        assert (mock_simpledrm_slot->deactivated == true);
        assert (mock_simpledrm_slot->closed == true);
        assert (mock_simpledrm_slot->freed == true);
        assert (mock_freed_keyboards == 1);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card0") == NULL);

        card2 = ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card2");
        assert (card2 != NULL && card2 == mock_last_opened_renderer);
        assert (card2->terminal == fake_vt);
        assert (card2->activated == true);
        assert (manager.local_console_managed == true);
        assert (manager.local_console_is_text == false);
        assert (ply_list_get_length (manager.keyboards) == 1);
        card2_kbd = ply_list_node_get_data (ply_list_get_first_node (manager.keyboards));
        assert (card2_kbd->renderer == (ply_renderer_t *) card2);
        assert (card2_kbd->watched == true);

        free_devices_from_device_path (&manager, "/dev/dri/card2", true);
        free (mock_simpledrm_slot);
        mock_simpledrm_slot = NULL;
        assert (manager.local_console_managed == false);

        /* 8. When a failed DRM card falls back to its sibling *drmfb (/dev/fb0)
         * and later recovers on a DRM change retry, a failed retry leaves /dev/fb0
         * untouched while a successful open retires /dev/fb0 and transfers
         * local_console_terminal so Plymouth does not draw through both renderers. */
        mark_drm_device_failed (&manager, "/dev/dri/card3");
        mock_fb_name = "appledrmfb";
        mock_drm_syspath = "/sys/devices/platform/soc0/drm/card3";
        mock_drm_devnode = "/dev/dri/card3";
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);

        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/fb0",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_FRAME_BUFFER) == true);
        assert (mock_fb0_slot != NULL);
        assert (mock_fb0_slot->terminal == fake_vt);
        assert (manager.local_console_managed == true);
        assert (ply_hashtable_get_size (manager.renderers) == 1);

        /* Failed retry keeps /dev/fb0 alive. */
        mock_card3_should_open = false;
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card3",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_DRM) == false);
        assert (!mock_fb0_slot->deactivated && !mock_fb0_slot->closed && !mock_fb0_slot->freed);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb0") == mock_fb0_slot);
        assert (manager.local_console_managed == true);

        /* Successful recovery retires /dev/fb0 after open and transfers VT ownership. */
        mock_card3_should_open = true;
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card3",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_DRM) == true);
        assert (mock_fb0_alive_at_card3_open == true);
        assert (mock_fb0_slot->deactivated && mock_fb0_slot->closed && mock_fb0_slot->freed);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb0") == NULL);
        assert (ply_hashtable_get_size (manager.renderers) == 1);
        assert (ply_hashtable_get_size (manager.failed_drm_devices) == 0);
        card3 = ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card3");
        assert (card3 != NULL && card3->terminal == fake_vt && card3->activated);
        assert (manager.local_console_managed == true);
        /* Handover to card3 must NOT duplicate the text display for fake_vt. */
        assert (ply_list_get_length (manager.text_displays) == 1);

        free_devices_from_device_path (&manager, "/dev/dri/card3", true);
        free (mock_fb0_slot);
        mock_fb0_slot = NULL;
        assert (manager.local_console_renderer == NULL);
        assert (manager.local_console_managed == false);

        /* 8b. Removing /dev/fb0 clears its stale fb_path association on failed card3
         * so a later unrelated framebuffer reusing /dev/fb0 is NOT closed when card3 recovers. */
        mark_drm_device_failed (&manager, "/dev/dri/card3");
        mock_fb_name = "appledrmfb";
        mock_drm_syspath = "/sys/devices/platform/soc0/drm/card3";
        mock_drm_devnode = "/dev/dri/card3";
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/fb0",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_FRAME_BUFFER) == true);
        free_devices_from_device_path (&manager, "/dev/fb0", true);
        free (mock_fb0_slot);
        mock_fb0_slot = NULL;
        assert (get_failed_drm_fb_device (&manager, "/dev/dri/card3") == NULL);

        /* Unrelated framebuffer opens at /dev/fb0 -> card3 recovery must leave it alive. */
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/fb0",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_FRAME_BUFFER) == true);
        assert (mock_fb0_slot != NULL);
        mock_card3_should_open = true;
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card3",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_DRM) == true);
        assert (!mock_fb0_slot->deactivated && !mock_fb0_slot->closed && !mock_fb0_slot->freed);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb0") == mock_fb0_slot);
        assert (ply_list_get_length (manager.text_displays) == 1);
        free_devices_from_device_path (&manager, "/dev/dri/card3", true);
        free_devices_from_device_path (&manager, "/dev/fb0", true);
        free (mock_fb0_slot);
        mock_fb0_slot = NULL;

        /* 8c. Forced framebuffer (PLY_DEVICE_MANAGER_FLAGS_FORCE_FRAME_BUFFER) must
         * NEVER be retired when a previously failed DRM card later recovers. */
        manager.flags |= PLY_DEVICE_MANAGER_FLAGS_FORCE_FRAME_BUFFER;
        mark_drm_device_failed (&manager, "/dev/dri/card3");
        record_failed_drm_fb_device (&manager, "/dev/dri/card3", "/dev/fb0");
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/fb0",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_FRAME_BUFFER) == true);
        assert (get_failed_drm_fb_device (&manager, "/dev/dri/card3") == NULL);
        mock_card3_should_open = true;
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card3",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_DRM) == true);
        assert (!mock_fb0_slot->deactivated && !mock_fb0_slot->closed && !mock_fb0_slot->freed);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb0") == mock_fb0_slot);
        free_devices_from_device_path (&manager, "/dev/dri/card3", true);
        free_devices_from_device_path (&manager, "/dev/fb0", true);
        free (mock_fb0_slot);
        mock_fb0_slot = NULL;
        manager.flags &= ~PLY_DEVICE_MANAGER_FLAGS_FORCE_FRAME_BUFFER;

        /* 9. Multi-card legacy-input VT ownership: card3 fails -> /dev/fb0 takes
         * fake_vt -> a second working DRM card (/dev/dri/card4) opens without a
         * terminal -> card3 recovers, retires /dev/fb0, and inherits fake_vt even
         * while card4 stays open. Conversely, if card4 already owns fake_vt,
         * retiring /dev/fb0 does not steal fake_vt from card4. */
        mark_drm_device_failed (&manager, "/dev/dri/card3");
        mock_fb_name = "appledrmfb";
        mock_drm_syspath = "/sys/devices/platform/soc0/drm/card3";
        mock_drm_devnode = "/dev/dri/card3";
        assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);
        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/fb0",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_FRAME_BUFFER) == true);
        assert (mock_fb0_slot != NULL && mock_fb0_slot->terminal == fake_vt);
        assert (manager.local_console_renderer == (ply_renderer_t *) mock_fb0_slot);

        assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                               "/dev/dri/card4",
                                                               NULL,
                                                               PLY_RENDERER_TYPE_DRM) == true);
        {
                mock_renderer_t *card4 = ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card4");
                assert (card4 != NULL && card4->terminal == NULL);
                assert (manager.local_console_renderer == (ply_renderer_t *) mock_fb0_slot);
                assert (ply_hashtable_get_size (manager.renderers) == 2);

                mock_card3_should_open = true;
                assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                                       "/dev/dri/card3",
                                                                       NULL,
                                                                       PLY_RENDERER_TYPE_DRM) == true);
                assert (mock_fb0_slot->deactivated && mock_fb0_slot->closed && mock_fb0_slot->freed);
                assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb0") == NULL);
                card3 = ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card3");
                assert (card3 != NULL && card3->terminal == fake_vt);
                assert (card4->terminal == NULL);
                assert (manager.local_console_renderer == (ply_renderer_t *) card3);
                assert (manager.local_console_managed == true);
                assert (ply_hashtable_get_size (manager.renderers) == 2);

                /* Removing the console owner clears local_console_managed even with card4 alive. */
                free_devices_from_device_path (&manager, "/dev/dri/card3", true);
                free (mock_fb0_slot);
                mock_fb0_slot = NULL;
                assert (manager.local_console_renderer == NULL);
                assert (manager.local_console_managed == false);
                assert (ply_hashtable_get_size (manager.renderers) == 1);

                free_devices_from_device_path (&manager, "/dev/dri/card4", true);
                assert (ply_hashtable_get_size (manager.renderers) == 0);

                /* Converse: card4 owns fake_vt first; card3 fails -> fb0 gets no VT ->
                 * card3 recovers and retires fb0 without stealing fake_vt from card4. */
                assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                                       "/dev/dri/card4",
                                                                       NULL,
                                                                       PLY_RENDERER_TYPE_DRM) == true);
                card4 = ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card4");
                assert (card4 != NULL && card4->terminal == fake_vt);
                assert (manager.local_console_renderer == (ply_renderer_t *) card4);

                mark_drm_device_failed (&manager, "/dev/dri/card3");
                assert (fb_device_has_drm_device (&manager, mock_fb0_dev) == false);
                assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                                       "/dev/fb0",
                                                                       NULL,
                                                                       PLY_RENDERER_TYPE_FRAME_BUFFER) == true);
                assert (mock_fb0_slot != NULL && mock_fb0_slot->terminal == NULL);
                assert (manager.local_console_renderer == (ply_renderer_t *) card4);

                assert (create_devices_for_terminal_and_renderer_type (&manager,
                                                                       "/dev/dri/card3",
                                                                       NULL,
                                                                       PLY_RENDERER_TYPE_DRM) == true);
                assert (mock_fb0_slot->deactivated && mock_fb0_slot->closed && mock_fb0_slot->freed);
                card3 = ply_hashtable_lookup (manager.renderers, (void *) "/dev/dri/card3");
                assert (card3 != NULL && card3->terminal == NULL);
                assert (manager.local_console_renderer == (ply_renderer_t *) card4);

                free_devices_from_device_path (&manager, "/dev/dri/card3", true);
                free_devices_from_device_path (&manager, "/dev/dri/card4", true);
                free (mock_fb0_slot);
                mock_fb0_slot = NULL;
        }

        /* 10. Post-DeviceTimeout arrival order: /dev/fb1 (*drmfb) arrives before
         * /dev/dri/card1 and is initially skipped; when /dev/dri/card1 then fails
         * ply_renderer_open(), Plymouth rescans SUBSYSTEM_FRAME_BUFFER and opens
         * /dev/fb1 immediately. Repeated failures do not rescan, and in_timeout_drm_scan
         * suppresses mid-scan framebuffer rescans. */
        manager.device_timeout_elapsed = true;
        manager.in_timeout_drm_scan = false;
        manager.found_fb_device = 0;
        mock_fb_name = "appledrmfb";
        mock_fb1_syspath = "/sys/devices/platform/soc1/graphics/fb1";
        mock_drm1_syspath = "/sys/devices/platform/soc1/drm/card1";
        mock_drm1_devnode = "/dev/dri/card1";
        mock_fb_subsystem_scans = 0;

        /* fb1 arrives first while card1 has not failed yet -> skipped. */
        assert (create_devices_for_udev_device (&manager, mock_fb1_dev) == false);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb1") == NULL);

        /* card1 arrives and fails -> records failure and rescans SUBSYSTEM_FRAME_BUFFER -> opens fb1. */
        assert (create_devices_for_udev_device (&manager, mock_card1_dev) == false);
        assert (mock_fb_subsystem_scans == 1);
        assert (manager.found_fb_device == 1);
        {
                mock_renderer_t *fb1 = ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb1");
                assert (fb1 != NULL && fb1->opened && fb1->terminal == fake_vt);
                assert (manager.local_console_renderer == (ply_renderer_t *) fb1);
        }

        /* Repeated failure on already-failed card1 does not rescan SUBSYSTEM_FRAME_BUFFER. */
        assert (create_devices_for_udev_device (&manager, mock_card1_dev) == false);
        assert (mock_fb_subsystem_scans == 1);

        free_devices_from_device_path (&manager, "/dev/fb1", true);
        free_devices_from_device_path (&manager, "/dev/dri/card1", true);
        assert (ply_hashtable_get_size (manager.renderers) == 0);
        assert (ply_hashtable_get_size (manager.failed_drm_devices) == 0);

        /* During create_devices_from_udev()'s DRM scan, in_timeout_drm_scan avoids mid-scan rescan. */
        manager.in_timeout_drm_scan = true;
        assert (create_devices_for_udev_device (&manager, mock_card1_dev) == false);
        assert (mock_fb_subsystem_scans == 1);
        assert (ply_hashtable_lookup (manager.renderers, (void *) "/dev/fb1") == NULL);
        manager.in_timeout_drm_scan = false;

        free_failed_drm_devices (&manager);
        ply_hashtable_free (manager.renderers);
        ply_hashtable_free (manager.input_devices);
        ply_list_free (manager.keyboards);
        ply_list_free (manager.pixel_displays);
        ply_list_free (manager.text_displays);

        puts ("PASS: fb_device_has_drm_device matches *drmfb without udev race, rescans fbdev on post-timeout DRM failure, tracks local_console_renderer across multi-card recovery, and keeps simpledrm alive across render-only card failures");
        return 0;
}
