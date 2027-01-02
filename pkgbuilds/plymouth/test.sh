#!/usr/bin/env bash
# Self-contained regression tests for the plymouth aarch64 shadow patches:
# fbdev/drm handover race fix (both *drmfb fast-path and truncated-name udev
# fallback), renderer nonblocking terminal input hunks, and hook shell syntax.
# Read-only /workspace safe, zero network access.
set -euo pipefail

pkg_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

mkdir -p \
  "$scratch/src/libply-splash-core" \
  "$scratch/src/plugins/renderers/drm" \
  "$scratch/src/plugins/renderers/frame-buffer"

cat >"$scratch/src/libply-splash-core/ply-device-manager.c" <<'__PLY_DM__'
        ply_hashtable_foreach (manager->renderers, (ply_hashtable_foreach_func_t *) on_each_input_device_remove_from_renderer, input_device);
}

#ifdef HAVE_UDEV
static bool
drm_device_in_use (ply_device_manager_t *manager,
                   const char           *device_path)
{
        ply_renderer_t *renderer;

        renderer = ply_hashtable_lookup (manager->renderers, (void *) device_path);

        return renderer != NULL;
}

static bool
fb_device_has_drm_device (ply_device_manager_t *manager,
                          struct udev_device   *fb_device)
{
        struct udev_enumerate *card_matches;
        struct udev_list_entry *card_entry;
        const char *id_path;
        bool has_drm_device = false;

        /* We want to see if the framebuffer is associated with a DRM-capable
         * graphics card, if it is, we'll use the DRM device */
        card_matches = udev_enumerate_new (manager->udev_context);
        udev_enumerate_add_match_is_initialized (card_matches);
        udev_enumerate_add_match_parent (card_matches, udev_device_get_parent (fb_device));
        udev_enumerate_add_match_subsystem (card_matches, "drm");
        id_path = udev_device_get_property_value (fb_device, "ID_PATH");
        udev_enumerate_add_match_property (card_matches, "ID_PATH", id_path);

        ply_trace ("trying to find associated drm node for fb device (path: %s)", id_path);

        udev_enumerate_scan_devices (card_matches);

        /* there should only ever be at most one match so we don't iterate through
         * the list, but just look at the first entry */
        card_entry = udev_enumerate_get_list_entry (card_matches);

        if (card_entry != NULL) {
                struct udev_device *card_device = NULL;
                const char *card_node;
                const char *card_path;

                card_path = udev_list_entry_get_name (card_entry);
                card_device = udev_device_new_from_syspath (manager->udev_context, card_path);
                card_node = udev_device_get_devnode (card_device);
                if (card_node != NULL && drm_device_in_use (manager, card_node))
                        has_drm_device = true;
                else
                        ply_trace ("no card node!");

                udev_device_unref (card_device);
        } else {
                ply_trace ("no card entry!");
        }

        udev_enumerate_unref (card_matches);
        return has_drm_device;
}

static bool
syspath_is_simpledrm (const char *syspath)
{
        return ply_string_has_suffix (syspath, "simple-framebuffer.0/drm/card0");
}
#endif
__PLY_DM__

patch_out=$(patch -d "$scratch" -Np1 --fuzz=0 --no-backup-if-mismatch \
  -i "$pkg_dir/0001-ply-device-manager-Fix-race-in-fb_device_has_drm_dev.patch" 2>&1) || {
  printf '%s\n' "$patch_out" >&2
  exit 1
}

# 1. Verify fb_device_has_drm_device() via compiled C test against patched source
cat >"$scratch/test_fb_drm.c" <<'__TEST_FB__'
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define HAVE_UDEV 1
#define ply_trace(fmt, ...) do { if (0) printf (fmt, ##__VA_ARGS__); } while (0)

struct udev { int dummy; };
struct udev_device { const char *name; const char *devnode; };
struct udev_enumerate { int dummy; };
struct udev_list_entry { const char *syspath; };
typedef struct { const char *active_node; } ply_hashtable_t;
typedef void ply_renderer_t;

typedef struct {
        struct udev     *udev_context;
        ply_hashtable_t *renderers;
} ply_device_manager_t;

static int g_udev_scans = 0;
static struct udev_device g_parent_dev = { 0 };
static struct udev_device g_card_dev = { .devnode = "/dev/dri/card0" };
static struct udev_enumerate g_enum_obj = { 0 };
static struct udev_list_entry g_entry_obj = { .syspath = "/sys/devices/platform/spi0/drm/card0" };
static bool g_has_udev_card = false;

static bool
ply_string_has_suffix (const char *str, const char *suffix)
{
        size_t str_len, suffix_len;

        if (str == NULL || suffix == NULL)
                return false;

        str_len = strlen (str);
        suffix_len = strlen (suffix);

        if (suffix_len > str_len)
                return false;

        return strcmp (str + (str_len - suffix_len), suffix) == 0;
}

static void *
ply_hashtable_lookup (ply_hashtable_t *ht, void *key)
{
        if (ht && ht->active_node && key && strcmp (ht->active_node, (const char *) key) == 0)
                return (void *) (uintptr_t) 0x1;
        return NULL;
}

static const char *
udev_device_get_sysattr_value (struct udev_device *dev, const char *attr)
{
        assert (strcmp (attr, "name") == 0);
        return dev->name;
}

static struct udev_device *
udev_device_get_parent (struct udev_device *dev)
{
        (void) dev;
        return &g_parent_dev;
}

static const char *
udev_device_get_property_value (struct udev_device *dev, const char *key)
{
        (void) dev;
        assert (strcmp (key, "ID_PATH") == 0);
        return "platform-spi0";
}

static struct udev_enumerate *
udev_enumerate_new (struct udev *u)
{
        (void) u;
        return &g_enum_obj;
}

static int udev_enumerate_add_match_is_initialized (struct udev_enumerate *e) { (void) e; return 0; }
static int udev_enumerate_add_match_parent (struct udev_enumerate *e, struct udev_device *p) { (void) e; (void) p; return 0; }
static int udev_enumerate_add_match_subsystem (struct udev_enumerate *e, const char *s) { (void) e; (void) s; return 0; }
static int udev_enumerate_add_match_property (struct udev_enumerate *e, const char *k, const char *v) { (void) e; (void) k; (void) v; return 0; }

static int
udev_enumerate_scan_devices (struct udev_enumerate *e)
{
        (void) e;
        g_udev_scans++;
        return 0;
}

static struct udev_list_entry *
udev_enumerate_get_list_entry (struct udev_enumerate *e)
{
        (void) e;
        return g_has_udev_card ? &g_entry_obj : NULL;
}

static const char *
udev_list_entry_get_name (struct udev_list_entry *entry)
{
        return entry->syspath;
}

static struct udev_device *
udev_device_new_from_syspath (struct udev *u, const char *syspath)
{
        (void) u;
        assert (strcmp (syspath, g_entry_obj.syspath) == 0);
        return &g_card_dev;
}

static const char *
udev_device_get_devnode (struct udev_device *dev)
{
        return dev->devnode;
}

static struct udev_device *udev_device_unref (struct udev_device *d) { (void) d; return NULL; }
static struct udev_enumerate *udev_enumerate_unref (struct udev_enumerate *e) { (void) e; return NULL; }

/* Pull in only the patched #ifdef HAVE_UDEV block. */
__TEST_FB__

sed -n '/^#ifdef HAVE_UDEV$/,/^#endif$/p' \
  "$scratch/src/libply-splash-core/ply-device-manager.c" >>"$scratch/test_fb_drm.c"

cat >>"$scratch/test_fb_drm.c" <<'__TEST_FB_MAIN__'

int main (void)
{
        struct udev udev_ctx = { 0 };
        ply_hashtable_t renderers = { .active_node = NULL };
        ply_device_manager_t mgr = { .udev_context = &udev_ctx, .renderers = &renderers };
        struct udev_device apple = { .name = "appledrmfb" };
        struct udev_device simple = { .name = "simpledrmdrmfb" };
        struct udev_device i915 = { .name = "i915drmfb" };
        struct udev_device bare = { .name = "drmfb" };
        struct udev_device truncated = { .name = "panel-mipi-dbid" };
        struct udev_device efifb = { .name = "efifb" };
        struct udev_device missing = { .name = NULL };

        /* 1. *drmfb fast-path matches without racing udev enumeration. */
        assert (fb_device_has_drm_device (&mgr, &apple) == true);
        assert (fb_device_has_drm_device (&mgr, &simple) == true);
        assert (fb_device_has_drm_device (&mgr, &i915) == true);
        assert (fb_device_has_drm_device (&mgr, &bare) == true);
        assert (g_udev_scans == 0);

        /* 2. Truncated 16-byte fb_fix_screeninfo.id falls back to udev DRM lookup. */
        g_has_udev_card = true;
        renderers.active_node = "/dev/dri/card0";
        assert (fb_device_has_drm_device (&mgr, &truncated) == true);
        assert (g_udev_scans == 1);

        /* 3. Truncated name without an active DRM renderer returns false. */
        renderers.active_node = NULL;
        assert (fb_device_has_drm_device (&mgr, &truncated) == false);
        assert (g_udev_scans == 2);

        /* 4. Plain fbdev and NULL sysfs name return false without a DRM match. */
        g_has_udev_card = false;
        assert (fb_device_has_drm_device (&mgr, &efifb) == false);
        assert (fb_device_has_drm_device (&mgr, &missing) == false);

        (void) syspath_is_simpledrm;
        puts ("PASS: fb_device_has_drm_device matches *drmfb and falls back for truncated names");
        return 0;
}
__TEST_FB_MAIN__

gcc -O2 -Wall -Wextra -Werror "$scratch/test_fb_drm.c" -o "$scratch/test_fb_drm"
out=$("$scratch/test_fb_drm")
printf '%s\n' "$out"
grep -Fq 'PASS:' <<<"$out"

# 2. Verify 0001-ply-terminal patches both drm and frame-buffer renderers to use ply_terminal_watch_for_input + nonblocking input_fd
grep -Fq 'src/plugins/renderers/drm/plugin.c' "$pkg_dir/0001-ply-terminal-Keep-terminal-input-nonblocking.patch"
grep -Fq 'src/plugins/renderers/frame-buffer/plugin.c' "$pkg_dir/0001-ply-terminal-Keep-terminal-input-nonblocking.patch"
grep -Fq 'terminal_fd = ply_terminal_get_input_fd (terminal);' "$pkg_dir/0001-ply-terminal-Keep-terminal-input-nonblocking.patch"
grep -Fq 'ply_terminal_watch_for_input (backend->terminal,' "$pkg_dir/0001-ply-terminal-Keep-terminal-input-nonblocking.patch"
grep -Fq 'ply_terminal_stop_watching_for_input (backend->terminal,' "$pkg_dir/0001-ply-terminal-Keep-terminal-input-nonblocking.patch"
echo "PASS: ply-terminal patch covers drm and frame-buffer renderer input callbacks"

# 3. Verify shell syntax of initcpio hooks, install script, and check helper
for shf in \
  plymouth.initcpio_hook \
  plymouth.initcpio_install \
  plymouth-shutdown.initcpio_install \
  plymouth.install \
  check-keyboard-lifetime.sh; do
  bash -n "$pkg_dir/$shf"
done
echo "PASS: plymouth hook and helper shell syntax"
