/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Regression test: fb_device_has_drm_device() matches *drmfb without racing
 * udev enumeration, and falls back to udev DRM lookup when 16-byte
 * fb_fix_screeninfo.id truncates the "drmfb" suffix (e.g. panel-mipi-dbid). */
#include "config.h"
#include <assert.h>
#include <libudev.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define udev_device_get_sysattr_value mock_udev_device_get_sysattr_value
#define udev_device_get_parent mock_udev_device_get_parent
#define udev_device_get_driver mock_udev_device_get_driver
#define udev_device_get_syspath mock_udev_device_get_syspath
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

static const char *mock_fb_name;
static const char *mock_drm_syspath;
static const char *mock_drm_devnode;
static const char *mock_render_syspath;
static const char *mock_render_devnode;
static const char *mock_dev_syspath;
static const char *mock_parent_driver;
static int mock_udev_scans;

static struct udev_device *mock_parent_dev = (struct udev_device *) (uintptr_t) 0x1111;
static struct udev_device *mock_card_dev = (struct udev_device *) (uintptr_t) 0x2222;
static struct udev_device *mock_render_dev = (struct udev_device *) (uintptr_t) 0x2223;
static struct udev_enumerate *mock_enum_obj = (struct udev_enumerate *) (uintptr_t) 0x3333;
static struct udev_list_entry *mock_render_entry_obj = (struct udev_list_entry *) (uintptr_t) 0x4443;
static struct udev_list_entry *mock_entry_obj = (struct udev_list_entry *) (uintptr_t) 0x4444;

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
        (void) dev;
        return mock_parent_dev;
}

static const char *
mock_udev_device_get_driver (struct udev_device *dev)
{
        assert (dev == mock_parent_dev);
        return mock_parent_driver;
}

static const char *
mock_udev_device_get_syspath (struct udev_device *dev)
{
        (void) dev;
        return mock_dev_syspath;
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
        if (mock_render_syspath != NULL && strcmp (syspath, mock_render_syspath) == 0)
                return mock_render_dev;
        assert (mock_drm_syspath != NULL && strcmp (syspath, mock_drm_syspath) == 0);
        return mock_card_dev;
}

static const char *
mock_udev_device_get_devnode (struct udev_device *dev)
{
        if (dev == mock_render_dev)
                return mock_render_devnode;
        assert (dev == mock_card_dev);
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
        return mock_enum_obj;
}

static int
mock_udev_enumerate_add_match_is_initialized (struct udev_enumerate *e)
{
        (void) e;
        return 0;
}

static int
mock_udev_enumerate_add_match_parent (struct udev_enumerate *e, struct udev_device *p)
{
        (void) e; (void) p;
        return 0;
}

static int
mock_udev_enumerate_add_match_subsystem (struct udev_enumerate *e, const char *s)
{
        (void) e; (void) s;
        return 0;
}

static int
mock_udev_enumerate_add_match_property (struct udev_enumerate *e, const char *k, const char *v)
{
        (void) e; (void) k; (void) v;
        return 0;
}

static int
mock_udev_enumerate_scan_devices (struct udev_enumerate *e)
{
        (void) e;
        mock_udev_scans++;
        return 0;
}

static struct udev_list_entry *
mock_udev_enumerate_get_list_entry (struct udev_enumerate *e)
{
        (void) e;
        if (mock_render_syspath != NULL)
                return mock_render_entry_obj;
        return mock_drm_syspath != NULL ? mock_entry_obj : NULL;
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
        if (entry == mock_render_entry_obj)
                return mock_render_syspath;
        assert (entry == mock_entry_obj);
        return mock_drm_syspath;
}

static struct udev_list_entry *
mock_udev_list_entry_get_next (struct udev_list_entry *entry)
{
        if (entry == mock_render_entry_obj)
                return mock_drm_syspath != NULL ? mock_entry_obj : NULL;
        return NULL;
}

#include "src/libply-splash-core/ply-device-manager.c"

int main (void)
{
        ply_device_manager_t manager = { 0 };
        struct udev_device *fb_dev = (struct udev_device *) (uintptr_t) 0x5555;

        manager.renderers = ply_hashtable_new (ply_hashtable_string_hash,
                                               ply_hashtable_string_compare);
        manager.failed_drm_devices = ply_hashtable_new (ply_hashtable_string_hash,
                                                        ply_hashtable_string_compare);

        /* 1. DRM-emulated *drmfb device recognized immediately without racing udev. */
        mock_fb_name = "appledrmfb";
        mock_drm_syspath = NULL;
        mock_drm_devnode = NULL;
        mock_render_syspath = NULL;
        mock_render_devnode = NULL;
        mock_udev_scans = 0;
        assert (fb_device_has_drm_device (&manager, fb_dev) == true);
        assert (mock_udev_scans == 0);

        mock_fb_name = "simpledrmdrmfb";
        assert (fb_device_has_drm_device (&manager, fb_dev) == true);
        assert (mock_udev_scans == 0);

        /* 2. Truncated 16-byte fb_fix_screeninfo.id (panel-mipi-dbid): falls back
         * to udev lookup and recognizes the in-use DRM renderer. */
        mock_fb_name = "panel-mipi-dbid";
        mock_drm_syspath = "/sys/devices/platform/spi0/drm/card0";
        mock_drm_devnode = "/dev/dri/card0";
        ply_hashtable_insert (manager.renderers, (void *) "/dev/dri/card0", (void *) (uintptr_t) 0x9999);
        assert (fb_device_has_drm_device (&manager, fb_dev) == true);
        assert (mock_udev_scans == 1);

        /* 3. Truncated name without an active DRM renderer returns false. */
        ply_hashtable_remove (manager.renderers, (void *) "/dev/dri/card0");
        assert (fb_device_has_drm_device (&manager, fb_dev) == false);
        assert (mock_udev_scans == 2);

        /* 4. *drmfb falls back to /dev/fb0 when its sibling DRM card failed
         * ply_renderer_open(), skipping /dev/dri/renderD* nodes first, while
         * leaving an unrelated *drmfb card on another GPU unaffected. */
        mark_drm_device_failed (&manager, "/dev/dri/card0");
        mock_fb_name = "appledrmfb";
        mock_render_syspath = "/sys/devices/platform/soc/drm/renderD128";
        mock_render_devnode = "/dev/dri/renderD128";
        mock_drm_syspath = "/sys/devices/platform/soc/drm/card0";
        mock_drm_devnode = "/dev/dri/card0";
        assert (fb_device_has_drm_device (&manager, fb_dev) == false);
        assert (mock_udev_scans == 3);

        mock_drm_syspath = "/sys/devices/platform/soc/drm/card1";
        mock_drm_devnode = "/dev/dri/card1";
        assert (fb_device_has_drm_device (&manager, fb_dev) == true);
        assert (mock_udev_scans == 4);

        /* Removing/recovering card0 clears failed state and restores fast path. */
        free_devices_from_device_path (&manager, "/dev/dri/card0", true);
        mock_render_syspath = NULL;
        mock_render_devnode = NULL;
        mock_drm_syspath = NULL;
        mock_drm_devnode = NULL;
        assert (fb_device_has_drm_device (&manager, fb_dev) == true);
        assert (mock_udev_scans == 4);

        /* 5. Plain fbdev or NULL sysfs name without DRM match returns false. */
        mock_fb_name = "efifb";
        mock_drm_syspath = NULL;
        assert (fb_device_has_drm_device (&manager, fb_dev) == false);
        mock_fb_name = NULL;
        assert (fb_device_has_drm_device (&manager, fb_dev) == false);

        /* 6. udev_device_is_simpledrm recognizes both x86 simple-framebuffer.0
         * and Device Tree simple-framebuffer parents (e.g. Apple Silicon) while
         * leaving native apple-drm as PLY_RENDERER_TYPE_DRM and preserving
         * verify_drm_device() policy for DT simpledrm. */
        mock_dev_syspath = "/sys/devices/platform/simple-framebuffer.0/drm/card0";
        mock_parent_driver = "simple-framebuffer";
        assert (udev_device_is_simpledrm (fb_dev) == true);

        mock_dev_syspath = "/sys/devices/platform/chosen/chosen:framebuffer/drm/card0";
        mock_parent_driver = "simple-framebuffer";
        assert (udev_device_is_simpledrm (fb_dev) == true);
        assert (verify_drm_device (&manager, fb_dev) == true);

        mock_dev_syspath = "/sys/devices/platform/soc/soc:display-subsystem/drm/card1";
        mock_parent_driver = "apple-drm";
        assert (udev_device_is_simpledrm (fb_dev) == false);

        free_failed_drm_devices (&manager);
        ply_hashtable_free (manager.renderers);
        puts ("PASS: fb_device_has_drm_device matches *drmfb without udev race and preserves fbdev fallback on DRM open failure");
        return 0;
}
