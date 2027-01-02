#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Offline self-test for pkgbuilds/fprintd: applies the real Aurora patches
# (0001 and 0005) with --fuzz=0 onto minimal upstream fprintd 1.94.5 function
# excerpts and runs both C-compiling Python test harnesses without network or
# libfprint/D-Bus dependencies. Full-tarball and upstream PAM meson tests also
# run in PKGBUILD check().

set -euo pipefail

pkg_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

mkdir -p "$scratch/src" "$scratch/utils"

cat >"$scratch/src/device.c" <<'__FPRINTD_DEVICE_C__'
#include <fprint.h>

#include <sys/types.h>
#include <pwd.h>
#include <errno.h>

#include "fprintd-dbus.h"
#include "fprintd.h"
#include "storage.h"


static void
stoppable_action_completed (FprintDevice *rdev)
{
  g_autoptr(SessionData) session = NULL;
  FprintDevicePrivate *priv = fprint_device_get_instance_private (rdev);
  FprintDBusDevice *dbus_dev = FPRINT_DBUS_DEVICE (rdev);

  session = session_data_get (priv);

  /* Return the cancellation or reset action right away if vanished. */
  if (priv->current_cancel_invocation)
    {
      switch (priv->current_action)
        {
        case ACTION_VERIFY:
        case ACTION_IDENTIFY:
          fprint_dbus_device_complete_verify_stop (dbus_dev,
                                                   g_steal_pointer (&priv->current_cancel_invocation));
          break;

        case ACTION_ENROLL:
          fprint_dbus_device_complete_enroll_stop (dbus_dev,
                                                   g_steal_pointer (&priv->current_cancel_invocation));
          break;

        default:
          g_assert_not_reached ();
        }

      priv->current_action = ACTION_NONE;
      session->verify_status_reported = FALSE;
    }
  else if (g_cancellable_is_cancelled (priv->current_cancellable))
    {
      priv->current_action = ACTION_NONE;
      session->verify_status_reported = FALSE;
    }

  g_clear_object (&priv->current_cancellable);
}

static void
stoppable_action_stop (FprintDevice          *rdev,
                       GDBusMethodInvocation *invocation)
{
  FprintDevicePrivate *priv = fprint_device_get_instance_private (rdev);

  g_assert (priv->current_cancel_invocation == NULL);

  priv->current_cancel_invocation = invocation;

  /* We return only when the action was cancelled */
  if (priv->current_cancellable)
    g_cancellable_cancel (priv->current_cancellable);
  else
    stoppable_action_completed (rdev);
}

static void
_fprint_device_client_vanished (GDBusConnection *connection,
                                const char      *name,
                                FprintDevice    *rdev)
{
  g_autoptr(GError) error = NULL;
  g_autoptr(SessionData) session = NULL;
  FprintDevicePrivate *priv = fprint_device_get_instance_private (rdev);

  session = session_data_get (priv);

  /* Was that the client that claimed the device? */
  if (session != NULL &&
      g_strcmp0 (session->sender, name) == 0)
    {
      g_cancellable_cancel (priv->current_cancellable);

      if (!priv->current_cancellable)
        {
          /* This isn't optimal, but for verify/identify/enroll we expect the stop
           * command. And we use current_cancellable as a flag to know that the
           * underlying operation has finished already.
           * If it has finished, unset the current_action. */
          switch (priv->current_action)
            {
            case ACTION_VERIFY:
            case ACTION_IDENTIFY:
            case ACTION_ENROLL:
              priv->current_action = ACTION_NONE;
              break;

            default:
              break;
            }
        }

      while (priv->current_action != ACTION_NONE)
        g_main_context_iteration (NULL, TRUE);

      /* The session may have disappeared at this point if the device
       * was already closing. */
      g_clear_pointer (&session, session_data_unref);
      session = session_data_get (priv);
      if (session && !fp_device_close_sync (priv->dev, NULL, &error))
        g_critical ("Error closing device after disconnect: %s", error->message);

      session_data_set_new (priv, NULL, NULL);
    }
  g_hash_table_remove (priv->clients, name);

  if (g_hash_table_size (priv->clients) == 0)
    g_object_notify (G_OBJECT (rdev), "busy");
}

static const char *
enroll_result_to_name (gboolean completed, gboolean enrolled, GError *error)
{
  if (!error)
    {
      if (!completed)
        return "enroll-stage-passed";
      else if (enrolled)
        return "enroll-completed";
      else
        return "enroll-failed";
    }

  if (error->domain == FP_DEVICE_RETRY)
    {
      switch (error->code)
        {
        case FP_DEVICE_RETRY_TOO_SHORT:
          return "enroll-swipe-too-short";

        case FP_DEVICE_RETRY_CENTER_FINGER:
          return "enroll-finger-not-centered";

        case FP_DEVICE_RETRY_REMOVE_FINGER:
          return "enroll-remove-and-retry";

        case FP_DEVICE_RETRY_TOO_FAST:
          return "enroll-too-fast";

        default:
          return "enroll-retry-scan";
        }
    }
  else
    {
      /* Which errors should be mapped to disconnection?
       * Are drivers/libfprint/fprintd really in agreement here?
       */
      if (g_error_matches (error, FP_DEVICE_ERROR, FP_DEVICE_ERROR_PROTO))
        return "enroll-disconnected";
      else if (g_error_matches (error, FP_DEVICE_ERROR, FP_DEVICE_ERROR_REMOVED))
        return "enroll-disconnected";
      else if (g_error_matches (error, FP_DEVICE_ERROR, FP_DEVICE_ERROR_TOO_HOT))
        return "enroll-disconnected";
      else if (g_error_matches (error, FP_DEVICE_ERROR, FP_DEVICE_ERROR_DATA_FULL))
        return "enroll-data-full";
      else if (g_error_matches (error, FP_DEVICE_ERROR, FP_DEVICE_ERROR_DATA_DUPLICATE))
        return "enroll-duplicate";
      else if (g_error_matches (error, G_IO_ERROR, G_IO_ERROR_CANCELLED))
        return "enroll-failed";

      return "enroll-unknown-error";
    }
}

static void
enroll_cb (FpDevice *dev, GAsyncResult *res, void *user_data)
{
  g_autoptr(GError) error = NULL;
  FprintDevice *rdev = user_data;
  FprintDevicePrivate *priv = fprint_device_get_instance_private (rdev);

  g_autoptr(FpPrint) print = NULL;
  const char *name;

  print = fp_device_enroll_finish (dev, res, &error);

  /* We need to special case the issue where the on device storage
   * is completely full. In that case, we check whether we can delete
   * a print that is not coming from us; assuming it is from an old
   * installation.
   * We do this synchronously, which is not great but should be good
   * enough. */
  if (g_error_matches (error, FP_DEVICE_ERROR, FP_DEVICE_ERROR_DATA_FULL))
    {
      g_debug ("Device storage is full");
      if (fp_device_has_feature (priv->dev, FP_DEVICE_FEATURE_STORAGE_LIST) &&
          try_delete_print (rdev))
        {
          /* Success? Then restart the operation */
          fp_device_enroll (priv->dev,
                            fprint_device_create_enroll_template (rdev, priv->enroll_data),
                            priv->current_cancellable,
                            enroll_progress_cb,
                            rdev,
                            NULL,
                            (GAsyncReadyCallback) enroll_cb,
                            rdev);
          return;
        }
    }

  name = enroll_result_to_name (TRUE, print != NULL, error);

  g_debug ("enroll_cb: result %s", name);

  if (print)
    {
      int r;
      r = store.print_data_save (print);
      if (r != 0)
        name = "enroll-failed";
    }

  g_signal_emit (rdev, signals[SIGNAL_ENROLL_STATUS], 0, name, TRUE);

  if (error && !g_error_matches (error, G_IO_ERROR, G_IO_ERROR_CANCELLED))
    g_warning ("Device reported an error during enroll: %s", error->message);

  stoppable_action_completed (rdev);
}

static void
enroll_identify_cb (FpDevice *dev, GAsyncResult *res, void *user_data)
{
  g_autoptr(GError) error = NULL;
  g_autoptr(FpPrint) matched_print = NULL;
  g_autoptr(FpPrint) found_print = NULL;
  FprintDevice *rdev = user_data;
  FprintDevicePrivate *priv = fprint_device_get_instance_private (rdev);
  const char *name;

  fp_device_identify_finish (dev, res, &matched_print, &found_print, &error);

  if (g_error_matches (error, FP_DEVICE_ERROR, FP_DEVICE_ERROR_DATA_NOT_FOUND))
    {
      g_clear_object (&found_print);
      g_clear_error (&error);
    }

  /* We may need to retry or error out. */
  if (error)
    {
      gboolean retry = error->domain == FP_DEVICE_RETRY;

      name = enroll_result_to_name (!retry, FALSE, error);
      g_signal_emit (rdev, signals[SIGNAL_ENROLL_STATUS], 0, name, !retry);

      /* Retry or clean up. */
      if (retry)
        {
          g_autoptr(GPtrArray) all_prints = NULL;

          all_prints = load_all_prints (rdev);
          fp_device_identify (priv->dev,
                              all_prints,
                              priv->current_cancellable,
                              NULL,
                              NULL,
                              NULL,
                              (GAsyncReadyCallback) enroll_identify_cb,
                              rdev);
        }
      else
        {
          if (!g_error_matches (error, G_IO_ERROR, G_IO_ERROR_CANCELLED))
            g_warning ("Device reported an error during identify for enroll: %s", error->message);

          stoppable_action_completed (rdev);
        }

      return;
    }

  /* Identify has finished (successfully), there are three possible cases:
   *  1. Match found in the gallery, in this case, we error out.
   *  2. No match found, but on-device print returned, we should delete it
   *  3. None of the above, we can just continue.
   */

  if (matched_print)
    {
      g_signal_emit (rdev, signals[SIGNAL_ENROLL_STATUS], 0, "enroll-duplicate", TRUE);

      stoppable_action_completed (rdev);
      return;
    }

  if (found_print && fp_device_has_feature (priv->dev, FP_DEVICE_FEATURE_STORAGE))
    {
      if (!fp_print_get_device_stored (found_print))
        g_critical ("libfprint driver bug: Returned device print not marked as stored on device.");

      /* Try to delete the print (synchronously), and continue if it succeeds. */
      if (!fp_device_delete_print_sync (priv->dev,
                                        found_print,
                                        priv->current_cancellable,
                                        &error))
        {
          g_warning ("Failed to garbage collect duplicate print, cannot continue with enroll: %s",
                     error->message);
          g_signal_emit (rdev, signals[SIGNAL_ENROLL_STATUS], 0, "enroll-duplicate", TRUE);

          stoppable_action_completed (rdev);
          return;
        }
    }

  g_signal_emit (rdev, signals[SIGNAL_ENROLL_STATUS], 0, "enroll-stage-passed", FALSE);

  /* We are good and can start to enroll. */
  enroll_start (rdev);
}

static gboolean
fprint_device_enroll_start (FprintDBusDevice      *dbus_dev,
                            GDBusMethodInvocation *invocation,
                            const char            *finger_name)
{
  g_autoptr(GError) error = NULL;
  g_autoptr(FpPrint) existing_print = NULL;
  g_autoptr(SessionData) session = NULL;
  FprintDevice *rdev = FPRINT_DEVICE (dbus_dev);
  FprintDevicePrivate *priv = fprint_device_get_instance_private (rdev);
  FpFinger finger = finger_name_to_fp_finger (finger_name);

  if (!_fprint_device_check_claimed (rdev, invocation, &error))
    {
      g_dbus_method_invocation_return_gerror (invocation, error);
      return TRUE;
    }

  if (finger == FP_FINGER_UNKNOWN)
    {
      g_set_error (&error, FPRINT_ERROR, FPRINT_ERROR_INVALID_FINGERNAME,
                   "Invalid finger name");
      g_dbus_method_invocation_return_gerror (invocation, error);
      return TRUE;
    }

  session = session_data_get (priv);
  store.print_data_load (priv->dev, finger,
                         session->username, &existing_print);

  if (!can_start_action (rdev, &error))
    {
      g_dbus_method_invocation_return_gerror (invocation, error);
      return TRUE;
    }

  if (existing_print)
    {
      if (!delete_enrolled_fingers (rdev, session->username, finger, &error))
        {
          g_dbus_method_invocation_return_gerror (invocation, error);
          return TRUE;
        }
    }

  g_debug ("start enrollment device %d finger %d", priv->id, finger);

  priv->current_cancellable = g_cancellable_new ();
  priv->enroll_data = finger;
  priv->current_action = ACTION_ENROLL;

  if (fp_device_has_feature (priv->dev, FP_DEVICE_FEATURE_STORAGE) &&
      !fp_device_has_feature (priv->dev, FP_DEVICE_FEATURE_STORAGE_LIST) &&
      is_first_enrollment (rdev))
    {
      g_autoptr(GError) clear_err = NULL;

      if (!fp_device_clear_storage_sync (priv->dev, NULL, &clear_err))
        g_warning ("Failed to clear storage before first enrollment: %s",
                   clear_err->message);
    }

  if (fp_device_has_feature (priv->dev, FP_DEVICE_FEATURE_IDENTIFY))
    {
      g_autoptr(GPtrArray) all_prints = load_all_prints (rdev);

      /* We (now) have the policy that there must be no duplicate prints.
       * We need to do this for MoC devices, as their "identify" function
       * will generally just identify across all device stored prints.
       * For MoH, we also do it. For consistency and because it allows us
       * to implement new features in the future (i.e. logging in/unlocking
       * the correct user without selecting it first).
       */
      fp_device_identify (priv->dev,
                          all_prints,
                          priv->current_cancellable,
                          NULL,
                          NULL,
                          NULL,
                          (GAsyncReadyCallback) enroll_identify_cb,
                          rdev);
    }
  else
    {
      /* We may still want to try to use verification to check for duplicates
       * if only one fingerprint was previously enrolled, or add more verify
       * stages up to a predefined limit */
      g_warning ("Device %s does not support duplicate identification and so "
                 "fprintd duplicate detection won't work",
                 fp_device_get_name (priv->dev));
      enroll_start (rdev);
    }

  fprint_dbus_device_complete_enroll_start (dbus_dev, invocation);

  return TRUE;
}

static gboolean
delete_enrolled_fingers (FprintDevice *rdev,
                         const char   *user,
                         FpFinger      finger,
                         GError      **error)
{
  g_autoptr(GError) device_error = NULL;
  FprintDevicePrivate *priv = fprint_device_get_instance_private (rdev);
  guint i;
  int r;

  if (finger != FP_FINGER_UNKNOWN)
    g_debug ("Deleting enrolled finger %s for user %s",
             fp_finger_to_name (finger), user);
  else
    g_debug ("Deleting enrolled fingers for user %s", user);

  if (!user_has_print_enrolled (rdev, user, finger))
    {
      if (finger != FP_FINGER_UNKNOWN)
        g_set_error (error, FPRINT_ERROR, FPRINT_ERROR_NO_ENROLLED_PRINTS,
                     "Fingerprint for finger %s is not enrolled",
                     fp_finger_to_name (finger));
      else
        g_set_error_literal (error, FPRINT_ERROR, FPRINT_ERROR_NO_ENROLLED_PRINTS,
                             "No fingerprint enrolled");

      return FALSE;
    }

  /* First try deleting the print from the device, we don't consider it
   * fatal if this does not work. */
  if (fp_device_has_feature (priv->dev, FP_DEVICE_FEATURE_STORAGE))
    {
      g_autoptr(GSList) prints = NULL;
      GSList *l;

      prints = store.discover_prints (priv->dev, user);

      for (l = prints; l != NULL; l = l->next)
        {
          g_autoptr(FpPrint) print = NULL;

          store.print_data_load (priv->dev,
                                 GPOINTER_TO_UINT (l->data),
                                 user,
                                 &print);

          if (print)
            {
              g_autoptr(GError) local_error = NULL;

              if (finger != FP_FINGER_UNKNOWN && fp_print_get_finger (print) != finger)
                continue;

              if (!fp_device_delete_print_sync (priv->dev, print, NULL, &local_error))
                {
                  g_warning ("Error deleting print from device: %s", local_error->message);
                  g_warning ("This might indicate an issue in the libfprint driver or in the fingerprint device.");

                  if (!device_error)
                    {
                      g_set_error (&device_error, FPRINT_ERROR,
                                   FPRINT_ERROR_PRINTS_NOT_DELETED_FROM_DEVICE,
                                   "Failed to delete print from device storage: %s",
                                   local_error->message);
                    }
                }
            }
        }
    }

  if (finger != FP_FINGER_UNKNOWN)
    {
      if ((r = store.print_data_delete (priv->dev, finger, user)) != 0)
        {
          if (user_has_print_enrolled (rdev, user, finger))
            {
              g_set_error (error, FPRINT_ERROR, FPRINT_ERROR_PRINTS_NOT_DELETED,
                           "Impossible to delete fingerprint reference "
                           "got error: %d", r);
              return FALSE;
            }
        }
    }
  else
    {
      g_autoptr(GError) local_error = NULL;

      for (i = FP_FINGER_FIRST; i <= FP_FINGER_LAST; i++)
        {
          if ((r = store.print_data_delete (priv->dev, i, user)) != 0)
            {
              if (local_error)
                continue;

              if (user_has_print_enrolled (rdev, user, i))
                {
                  g_set_error (&local_error, FPRINT_ERROR, FPRINT_ERROR_PRINTS_NOT_DELETED,
                               "Impossible to delete fingerprint reference "
                               "got error: %d", r);
                  /* Do not return yet, at least try to remove the remaining prints */
                }
            }
        }

      if (local_error)
        {
          g_propagate_error (error, g_steal_pointer (&local_error));
          return FALSE;
        }
    }

  if (device_error)
    {
      /* This is a low priority error, higher priority errors would have returned failure already */
      g_propagate_error (error, g_steal_pointer (&device_error));
      return FALSE;
    }

  return TRUE;
}
__FPRINTD_DEVICE_C__

cat >"$scratch/utils/enroll.c" <<'__FPRINTD_ENROLL_C__'
static void
enroll_result (GObject *object, const char *result, gboolean done, void *user_data)
{
  FprintEnrollStatus *enroll_status = user_data;

  g_print ("Enroll result: %s\n", result);
  if (done != FALSE)
    {
      if (g_str_equal (result, "enroll-completed"))
        *enroll_status = ENROLL_COMPLETED;
      else
        *enroll_status = ENROLL_FAILED;
    }
}
__FPRINTD_ENROLL_C__

for p in \
  0001-preserve-print-on-device-delete-failure.patch \
  0005-aurora-report-data-full-without-garbage-collection.patch; do
  if ! patch_out=$(patch -d "$scratch" -Np1 --fuzz=0 --no-backup-if-mismatch -i "$pkg_dir/$p" 2>&1); then
    printf '%s\n' "$patch_out" >&2
    exit 1
  fi
done

out_gate=$(python3 -B "$pkg_dir/test_account_gate.py" "$scratch/src/device.c")
printf '%s\n' "$out_gate"
grep -Fq 'PASS:' <<<"$out_gate"

out_cap=$(python3 -B "$pkg_dir/test_enroll_capacity.py" "$scratch/src/device.c" \
  --enroll-utils "$scratch/utils/enroll.c")
printf '%s\n' "$out_cap"
grep -Fq 'PASS:' <<<"$out_cap"
