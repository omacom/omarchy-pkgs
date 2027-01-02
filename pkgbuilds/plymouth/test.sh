#!/usr/bin/env bash
# Self-contained regression tests for the plymouth aarch64 shadow patches
# that are not already covered by check() alone (fbdev/drm handover race fix,
# coldplug-free systemd unit ordering, and shell hook syntax). Read-only
# /workspace safe, zero network access.
set -euo pipefail

pkg_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

mkdir -p "$scratch/src/libply-splash-core" "$scratch/systemd-units"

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

cat >"$scratch/systemd-units/plymouth-start.service.in" <<'__UNIT__'
[Unit]
Description=Show Plymouth Boot Screen
DefaultDependencies=no
Wants=systemd-ask-password-plymouth.path systemd-vconsole-setup.service
After=systemd-vconsole-setup.service systemd-udev-trigger.service systemd-udevd.service
Before=systemd-ask-password-plymouth.service
ConditionKernelCommandLine=!plymouth.enable=0
ConditionVirtualization=!container
IgnoreOnIsolate=true
__UNIT__

for p in \
  0001-ply-device-manager-Fix-race-in-fb_device_has_drm_dev.patch \
  0001-systemd-units-Start-plymouthd-without-waiting-for-coldplug.patch; do
  if ! patch_out=$(patch -d "$scratch" -Np1 --fuzz=0 --no-backup-if-mismatch -i "$pkg_dir/$p" 2>&1); then
    printf '%s\n' "$patch_out" >&2
    exit 1
  fi
done

# 1. Verify plymouth-start.service.in drops systemd-udev-trigger.service wait
grep -Fq 'After=systemd-vconsole-setup.service systemd-udevd.service dracut-pre-trigger.service' \
  "$scratch/systemd-units/plymouth-start.service.in"
! grep -Fq 'systemd-udev-trigger.service' "$scratch/systemd-units/plymouth-start.service.in"
echo "PASS: plymouth-start.service.in coldplug-free ordering"

# 2. Verify fb_device_has_drm_device() via compiled C test against patched source
cat >"$scratch/test_fb_drm.c" <<'__TEST_FB__'
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>

#define HAVE_UDEV 1

typedef struct { int dummy; } ply_device_manager_t;
struct udev_device { const char *name; };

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

static const char *
udev_device_get_sysattr_value (struct udev_device *dev, const char *attr)
{
        assert (strcmp (attr, "name") == 0);
        return dev->name;
}

/* Pull in only the patched #ifdef HAVE_UDEV block. */
__TEST_FB__

sed -n '/^#ifdef HAVE_UDEV$/,/^#endif$/p' \
  "$scratch/src/libply-splash-core/ply-device-manager.c" >>"$scratch/test_fb_drm.c"

cat >>"$scratch/test_fb_drm.c" <<'__TEST_FB_MAIN__'

int main (void)
{
        ply_device_manager_t mgr = { 0 };
        struct udev_device apple = { .name = "appledrmfb" };
        struct udev_device simple = { .name = "simpledrmfb" };
        struct udev_device i915 = { .name = "i915drmfb" };
        struct udev_device bare = { .name = "drmfb" };
        struct udev_device efifb = { .name = "efifb" };
        struct udev_device vesafb = { .name = "vesafb" };
        struct udev_device missing = { .name = NULL };

        assert (fb_device_has_drm_device (&mgr, &apple) == true);
        assert (fb_device_has_drm_device (&mgr, &simple) == true);
        assert (fb_device_has_drm_device (&mgr, &i915) == true);
        assert (fb_device_has_drm_device (&mgr, &bare) == true);
        assert (fb_device_has_drm_device (&mgr, &efifb) == false);
        assert (fb_device_has_drm_device (&mgr, &vesafb) == false);
        assert (fb_device_has_drm_device (&mgr, &missing) == false);

        (void) syspath_is_simpledrm;
        puts ("PASS: fb_device_has_drm_device recognizes *drmfb and handles NULL safely");
        return 0;
}
__TEST_FB_MAIN__

gcc -O2 -Wall -Wextra -Werror -Wno-unused-parameter "$scratch/test_fb_drm.c" -o "$scratch/test_fb_drm"
out=$("$scratch/test_fb_drm")
printf '%s\n' "$out"
grep -Fq 'PASS:' <<<"$out"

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
