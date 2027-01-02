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
#define SUBSYSTEM_INPUT "input"

#ifdef HAVE_UDEV
static void create_devices_from_udev (ply_device_manager_t *manager);
#endif

static bool create_devices_for_terminal_and_renderer_type (ply_device_manager_t *manager,

struct _ply_device_manager
{
        ply_event_loop_t                   *loop;
        ply_hashtable_t                    *terminals;
        ply_hashtable_t                    *renderers;
        ply_hashtable_t                    *input_devices;
        ply_terminal_t                     *local_console_terminal;
        const char                         *keymap;
        ply_list_t                         *keyboards;
        ply_list_t                         *text_displays;
        uint32_t                            device_timeout_elapsed : 1;
        uint32_t                            found_drm_device : 1;
        uint32_t                            found_fb_device : 1;
};

static void
free_keyboards_for_renderer (ply_device_manager_t *manager,
                             ply_renderer_t       *renderer)
{
        if (renderer == NULL) {
                manager->local_console_managed = false;
        }
}

static void
free_devices_from_device_path (ply_device_manager_t *manager,
                               const char           *device_path,
                               bool                  close)
{
        void *key = NULL;
        void *renderer = NULL;

        ply_hashtable_lookup_full (manager->renderers,
                                   (void *) device_path,
                                   &key,
                                   &renderer);

        if (renderer == NULL)
                return;

        free_displays_for_renderer (manager, renderer);
        free_keyboards_for_renderer (manager, renderer);

        ply_hashtable_remove (manager->renderers, (void *) device_path);
        free (key);

        (void) close;
}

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

static bool
dummy_create_tail (void)
{
                                renderer_type = PLY_RENDERER_TYPE_DRM;
                } else if (strcmp (subsystem, SUBSYSTEM_FRAME_BUFFER) == 0) {
                        ply_trace ("found frame buffer device %s", device_path);
                        if (!fb_device_has_drm_device (manager, device))
                                renderer_type = PLY_RENDERER_TYPE_FRAME_BUFFER;
                        else if (force_fb)
                                renderer_type = PLY_RENDERER_TYPE_FRAME_BUFFER;
                        else
                                ply_trace ("ignoring, since there's a DRM device associated with it");
                } else if (strcmp (subsystem, SUBSYSTEM_INPUT) == 0) {
                                                                                 renderer_type);
                        if (created) {
                                if (renderer_type == PLY_RENDERER_TYPE_DRM ||
                                    renderer_type == PLY_RENDERER_TYPE_SIMPLEDRM)
                                        manager->found_drm_device = 1;
                                if (renderer_type == PLY_RENDERER_TYPE_FRAME_BUFFER)
                                        manager->found_fb_device = 1;
                        }
                }
        }
}

static void
dummy_new_and_free (void)
{
        parse_vconsole_conf (manager);

        manager->terminals = ply_hashtable_new (ply_hashtable_string_hash, ply_hashtable_string_compare);
        manager->renderers = ply_hashtable_new (ply_hashtable_string_hash, ply_hashtable_string_compare);

        manager->local_console_terminal = ply_terminal_new (default_tty, manager->keymap);
        ply_terminal_open (manager->local_console_terminal);

        free ((void *) manager->keymap);

        free_renderers (manager);
        ply_hashtable_free (manager->renderers);

        free_input_devices (manager);
        ply_hashtable_free (manager->input_devices);

}

static void
create_text_displays_for_terminal (ply_device_manager_t *manager,
                                   ply_terminal_t       *terminal)
{
        ply_text_display_t *display;

        if (!ply_terminal_is_open (terminal)) {
                if (!ply_terminal_open (terminal)) {
                        ply_trace ("could not add terminal %s: %m",
                                   ply_terminal_get_name (terminal));
                        return;
                }
        }
}

static bool
create_devices_for_terminal_and_renderer_type (ply_device_manager_t *manager,
                                               const char           *device_path,
                                               ply_terminal_t       *terminal,
                                               ply_renderer_type_t   renderer_type)
{
        ply_renderer_t *renderer = NULL;
        ply_keyboard_t *keyboard = NULL;

        if (device_path != NULL)
                renderer = ply_hashtable_lookup (manager->renderers, (void *) device_path);

        if (renderer != NULL) {
                ply_trace ("ignoring device %s since it's already managed", device_path);
                return true;
        }

        /*
         * simpledrm udev remove events may arrive after normal drm device add
         * events, leaving the local_console unmanaged breaking legacy input.
         * Remove simpledrm renderers before adding drm renderers to avoid this.
         */
        if (renderer_type == PLY_RENDERER_TYPE_DRM) {
                ply_hashtable_foreach (manager->renderers,
                                       (ply_hashtable_foreach_func_t *)
                                       free_simpledrm_renderer,
                                       manager);
        }

        if (!terminal && !manager->local_console_managed &&
            manager->local_console_terminal != NULL &&
            ply_terminal_is_vt (manager->local_console_terminal))
                terminal = manager->local_console_terminal;

        ply_trace ("creating devices for %s (renderer type: %u) (terminal: %s)",
                   device_path ? : "", renderer_type, terminal ? ply_terminal_get_name (terminal) : "none");

        if (renderer_type != PLY_RENDERER_TYPE_NONE) {
                ply_renderer_t *old_renderer = NULL;
                bool force = manager->device_timeout_elapsed ||
                             (manager->flags & PLY_DEVICE_MANAGER_FLAGS_FORCE_OPEN);

                renderer = ply_renderer_new (renderer_type, device_path,
                                             terminal, manager->local_console_terminal);

                if (renderer != NULL && !ply_renderer_open (renderer, force)) {
                        ply_trace ("could not open renderer for %s", device_path);
                        ply_renderer_free (renderer);
                        renderer = NULL;

                        if (renderer_type != PLY_RENDERER_TYPE_AUTO)
                                return false;
                }

                if (renderer != NULL) {
                        old_renderer = ply_hashtable_lookup (manager->renderers,
                                                             (void *) ply_renderer_get_device_name (renderer));

                        if (old_renderer != NULL) {
                                ply_trace ("ignoring device %s since it's already managed",
                                           ply_renderer_get_device_name (renderer));
                                ply_renderer_free (renderer);

                                renderer = NULL;
                                return true;
                        }

                        add_input_devices_to_renderer (manager, renderer);
                }
        }

        if (renderer != NULL) {
                keyboard = ply_keyboard_new_for_renderer (renderer);
        }

        if (terminal != NULL) {
                create_text_displays_for_terminal (manager, terminal);

                if (terminal == manager->local_console_terminal) {
                        manager->local_console_is_text = renderer == NULL;
                        manager->local_console_managed = true;
                }
        }

        if (keyboard != NULL && manager->keyboards_activated) {

static void
create_devices_from_udev (ply_device_manager_t *manager)
{
        ply_trace ("Timeout elapsed, looking for devices from udev");

        create_devices_for_subsystem (manager, SUBSYSTEM_INPUT);
        create_devices_for_subsystem (manager, SUBSYSTEM_DRM);
        create_devices_for_subsystem (manager, SUBSYSTEM_FRAME_BUFFER);

        if (manager->found_drm_device || manager->found_fb_device)
                return;
}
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
#include <stdlib.h>
#include <string.h>

#define HAVE_UDEV 1
#define ply_trace(fmt, ...) do { if (0) printf (fmt, ##__VA_ARGS__); } while (0)
#define udev_list_entry_foreach(entry, first) for ((entry) = (first); (entry) != NULL; (entry) = udev_list_entry_get_next (entry))

struct udev { int dummy; };
struct udev_device { const char *name; const char *devnode; const char *parent_tag; };
struct udev_enumerate { int dummy; };
struct udev_list_entry { const char *syspath; struct udev_list_entry *next; };
typedef struct { const char *key; void *val; } ply_hashtable_t;
typedef struct { char *drm_path; char *fb_path; } ply_failed_drm_device_t;
typedef void ply_renderer_t;

typedef struct {
        struct udev     *udev_context;
        ply_hashtable_t *renderers;
        ply_hashtable_t *failed_drm_devices;
} ply_device_manager_t;

static int g_udev_scans = 0;
static int g_init_matches = 0;
static int g_id_path_matches = 0;
static struct udev_device g_parent0_dev = { 0 };
static struct udev_device g_parent1_dev = { 0 };
static struct udev_device *g_enum_parent = NULL;
static struct udev_device g_render_dev = { .devnode = "/dev/dri/renderD128" };
static struct udev_device g_card0_dev = { .devnode = "/dev/dri/card0" };
static struct udev_device g_card1_dev = { .devnode = "/dev/dri/card1" };
static struct udev_enumerate g_enum_obj = { 0 };
static struct udev_list_entry g_card0_entry = { .syspath = "/sys/devices/platform/spi0/drm/card0", .next = NULL };
static struct udev_list_entry g_card1_entry = { .syspath = "/sys/devices/platform/gpu1/drm/card1", .next = NULL };
static struct udev_list_entry g_render_entry = { .syspath = "/sys/devices/platform/spi0/drm/renderD128", .next = &g_card0_entry };
static bool g_has_udev_card = false;
static bool g_with_render_node = false;

static bool
ply_string_has_prefix (const char *str, const char *prefix)
{
        return str != NULL && prefix != NULL && strncmp (str, prefix, strlen (prefix)) == 0;
}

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
        if (ht && ht->key && key && strcmp (ht->key, (const char *) key) == 0)
                return ht->val;
        return NULL;
}

static void
ply_hashtable_insert (ply_hashtable_t *ht, void *key, void *data)
{
        ht->key = (const char *) key;
        ht->val = data;
}

static int
ply_hashtable_get_size (ply_hashtable_t *ht)
{
        return (ht && ht->key) ? 1 : 0;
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
        if (dev->parent_tag != NULL && strcmp (dev->parent_tag, "parent1") == 0)
                return &g_parent1_dev;
        return &g_parent0_dev;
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
        g_enum_parent = NULL;
        return &g_enum_obj;
}

static int udev_enumerate_add_match_is_initialized (struct udev_enumerate *e) { (void) e; g_init_matches++; return 0; }
static int udev_enumerate_add_match_parent (struct udev_enumerate *e, struct udev_device *p) { (void) e; g_enum_parent = p; return 0; }
static int udev_enumerate_add_match_subsystem (struct udev_enumerate *e, const char *s) { (void) e; (void) s; return 0; }
static int udev_enumerate_add_match_property (struct udev_enumerate *e, const char *k, const char *v) { (void) e; (void) v; if (strcmp (k, "ID_PATH") == 0) g_id_path_matches++; return 0; }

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
        if (!g_has_udev_card)
                return NULL;
        if (g_enum_parent == &g_parent1_dev)
                return &g_card1_entry;
        return g_with_render_node ? &g_render_entry : &g_card0_entry;
}

static struct udev_list_entry *
udev_list_entry_get_next (struct udev_list_entry *entry)
{
        return entry->next;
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
        if (strcmp (syspath, g_render_entry.syspath) == 0)
                return &g_render_dev;
        if (strcmp (syspath, g_card1_entry.syspath) == 0)
                return &g_card1_dev;
        assert (strcmp (syspath, g_card0_entry.syspath) == 0);
        return &g_card0_dev;
}

static const char *
udev_device_get_devnode (struct udev_device *dev)
{
        return dev->devnode;
}

static struct udev_device *udev_device_unref (struct udev_device *d) { (void) d; return NULL; }
static struct udev_enumerate *udev_enumerate_unref (struct udev_enumerate *e) { (void) e; return NULL; }

/* Pull in only the second #ifdef HAVE_UDEV block (DRM/fbdev helpers). */
__TEST_FB__

awk '/^#ifdef HAVE_UDEV$/ { block++ } block == 2 { print } block == 2 && /^#endif$/ { exit }' \
  "$scratch/src/libply-splash-core/ply-device-manager.c" >>"$scratch/test_fb_drm.c"

cat >>"$scratch/test_fb_drm.c" <<'__TEST_FB_MAIN__'

int main (void)
{
        struct udev udev_ctx = { 0 };
        ply_hashtable_t renderers = { 0 };
        ply_hashtable_t failed = { 0 };
        ply_device_manager_t mgr = {
                .udev_context = &udev_ctx,
                .renderers = &renderers,
                .failed_drm_devices = &failed,
        };
        struct udev_device apple = { .name = "appledrmfb", .devnode = "/dev/fb0" };
        struct udev_device apple_other = { .name = "appledrmfb", .devnode = "/dev/fb1", .parent_tag = "parent1" };
        struct udev_device simple = { .name = "simpledrmdrmfb", .devnode = "/dev/fb0" };
        struct udev_device i915 = { .name = "i915drmfb", .devnode = "/dev/fb0" };
        struct udev_device bare = { .name = "drmfb", .devnode = "/dev/fb0" };
        struct udev_device truncated = { .name = "panel-mipi-dbid", .devnode = "/dev/fb0" };
        struct udev_device efifb = { .name = "efifb", .devnode = "/dev/fb0" };
        struct udev_device missing = { .name = NULL };

        /* 1. *drmfb fast-path matches without racing udev enumeration. */
        assert (fb_device_has_drm_device (&mgr, &apple) == true);
        assert (fb_device_has_drm_device (&mgr, &simple) == true);
        assert (fb_device_has_drm_device (&mgr, &i915) == true);
        assert (fb_device_has_drm_device (&mgr, &bare) == true);
        assert (g_udev_scans == 0);

        /* 2. Truncated 16-byte fb_fix_screeninfo.id falls back to initialized + ID_PATH udev lookup. */
        g_has_udev_card = true;
        renderers.key = "/dev/dri/card0";
        renderers.val = (void *) "/dev/dri/card0";
        assert (fb_device_has_drm_device (&mgr, &truncated) == true);
        assert (g_udev_scans == 1);
        assert (g_init_matches == 1);
        assert (g_id_path_matches == 1);

        /* 3. Truncated name without an active DRM renderer returns false. */
        renderers.key = NULL;
        renderers.val = NULL;
        assert (fb_device_has_drm_device (&mgr, &truncated) == false);
        assert (g_udev_scans == 2);
        assert (g_init_matches == 2);
        assert (g_id_path_matches == 2);

        /* 4. *drmfb falls back to /dev/fb0 when its sibling DRM card failed
         * ply_renderer_open() (without requiring initialized/ID_PATH match and
         * skipping /dev/dri/renderD* nodes), records /dev/fb0 for later
         * retirement, and leaves an unrelated active card1 unaffected. */
        mark_drm_device_failed (&mgr, "/dev/dri/card0");
        renderers.key = "/dev/dri/card1";
        renderers.val = (void *) "/dev/dri/card1";
        g_with_render_node = true;
        assert (fb_device_has_drm_device (&mgr, &apple) == false);
        assert (g_udev_scans == 3);
        assert (g_init_matches == 2);
        assert (g_id_path_matches == 2);
        {
                ply_failed_drm_device_t *fe = failed.val;
                assert (fe != NULL && fe->fb_path != NULL && strcmp (fe->fb_path, "/dev/fb0") == 0);
        }
        assert (fb_device_has_drm_device (&mgr, &apple_other) == true);
        assert (g_udev_scans == 4);
        assert (g_init_matches == 2);
        assert (g_id_path_matches == 2);
        renderers.key = NULL;
        renderers.val = NULL;
        {
                ply_failed_drm_device_t *fe = failed.val;
                free (fe->fb_path);
                free (fe->drm_path);
                free (fe);
                failed.key = NULL;
                failed.val = NULL;
        }
        g_with_render_node = false;

        /* 5. Plain fbdev and NULL sysfs name return false without a DRM match. */
        g_has_udev_card = false;
        assert (fb_device_has_drm_device (&mgr, &efifb) == false);
        assert (fb_device_has_drm_device (&mgr, &missing) == false);

        (void) syspath_is_simpledrm;
        puts ("PASS: fb_device_has_drm_device matches *drmfb and preserves fbdev fallback on DRM failure");
        return 0;
}
__TEST_FB_MAIN__

gcc -O2 -Wall -Wextra -Werror "$scratch/test_fb_drm.c" -o "$scratch/test_fb_drm"
out=$("$scratch/test_fb_drm")
printf '%s\n' "$out"
grep -Fq 'PASS:' <<<"$out"

# 2. Verify shell syntax of initcpio hooks, install script, and check helper
for shf in \
  plymouth.initcpio_hook \
  plymouth.initcpio_install \
  plymouth-shutdown.initcpio_install \
  plymouth.install \
  check-keyboard-lifetime.sh; do
  bash -n "$pkg_dir/$shf"
done
echo "PASS: plymouth hook and helper shell syntax"
