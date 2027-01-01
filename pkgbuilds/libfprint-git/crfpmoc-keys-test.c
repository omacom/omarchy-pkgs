/*
 * Unit tests for crfpmoc persistent key loading/creation security & durability.
 *
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

#define _GNU_SOURCE

#include "crfpmoc-keys.h"

#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define SEED_LEN 32
#define CTX_LEN  32
#define TOT_LEN  (SEED_LEN + CTX_LEN)

static void
read_file_exact (const char *path,
                 uint8_t    *buf,
                 size_t      expected_len)
{
  struct stat st;
  int fd = open (path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
  assert (fd >= 0);
  assert (fstat (fd, &st) == 0);
  assert ((size_t) st.st_size == expected_len);
  ssize_t n = read (fd, buf, expected_len);
  assert (n == (ssize_t) expected_len);
  close (fd);
}

static void
write_file_raw (const char    *path,
                const uint8_t *buf,
                size_t         len,
                mode_t         mode)
{
  int fd = open (path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, mode);
  assert (fd >= 0);
  assert (fchmod (fd, mode) == 0);
  ssize_t n = write (fd, buf, len);
  assert (n == (ssize_t) len);
  close (fd);
}

static bool
failing_rng (uint8_t *buf,
             size_t   len,
             int     *err_out)
{
  (void) buf;
  (void) len;
  if (err_out)
    *err_out = ENOSYS;
  return false;
}

static char race_winner_path[512];
static uint8_t race_winner_bytes[TOT_LEN];
static bool race_injected = false;

static bool
racing_rng (uint8_t *buf,
            size_t   len,
            int     *err_out)
{
  if (!race_injected && len == TOT_LEN)
    {
      race_injected = true;
      write_file_raw (race_winner_path, race_winner_bytes, TOT_LEN, 0600);
    }
  return crfpmoc_os_getrandom (buf, len, err_out);
}

static void
make_temp_dir (char *tmpl)
{
  assert (mkdtemp (tmpl) != NULL);
  assert (chmod (tmpl, 0700) == 0);
}

static void
test_create_and_reload (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char key_path[512];
  char err[256] = { 0 };
  uint8_t s1[SEED_LEN], c1[CTX_LEN], s2[SEED_LEN], c2[CTX_LEN], raw[TOT_LEN];
  struct stat st;
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (key_path, sizeof (key_path), "%s/crfpmoc-keys", dir);

  assert (crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                            s1, SEED_LEN, c1, CTX_LEN,
                                            NULL, err, sizeof (err)));
  assert (lstat (key_path, &st) == 0);
  assert (S_ISREG (st.st_mode));
  assert ((st.st_mode & 0777) == 0600);
  assert (st.st_size == TOT_LEN);

  read_file_exact (key_path, raw, TOT_LEN);
  assert (memcmp (raw, s1, SEED_LEN) == 0);
  assert (memcmp (raw + SEED_LEN, c1, CTX_LEN) == 0);

  assert (crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                            s2, SEED_LEN, c2, CTX_LEN,
                                            NULL, err, sizeof (err)));
  assert (memcmp (s1, s2, SEED_LEN) == 0);
  assert (memcmp (c1, c2, CTX_LEN) == 0);

  unlink (key_path);
  rmdir (dir);
}

static void
test_legacy_format_preserved (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char key_path[512];
  char err[256] = { 0 };
  uint8_t legacy[TOT_LEN], s[SEED_LEN], c[CTX_LEN], after[TOT_LEN];
  struct stat st_before, st_after;
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (key_path, sizeof (key_path), "%s/crfpmoc-keys", dir);
  for (size_t i = 0; i < TOT_LEN; i++)
    legacy[i] = (uint8_t) (0xA0 ^ i);
  write_file_raw (key_path, legacy, TOT_LEN, 0600);
  assert (stat (key_path, &st_before) == 0);

  assert (crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                            s, SEED_LEN, c, CTX_LEN,
                                            failing_rng, err, sizeof (err)));
  assert (memcmp (s, legacy, SEED_LEN) == 0);
  assert (memcmp (c, legacy + SEED_LEN, CTX_LEN) == 0);
  assert (stat (key_path, &st_after) == 0);
  assert (st_before.st_ino == st_after.st_ino);
  read_file_exact (key_path, after, TOT_LEN);
  assert (memcmp (after, legacy, TOT_LEN) == 0);

  unlink (key_path);
  rmdir (dir);
}

static void
test_corrupt_size_fails_closed_and_preserves (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char key_path[512];
  char err[256] = { 0 };
  static const char corrupt[] = "corrupted-payload";
  uint8_t check[sizeof (corrupt) - 1], s[SEED_LEN], c[CTX_LEN];
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (key_path, sizeof (key_path), "%s/crfpmoc-keys", dir);
  write_file_raw (key_path, (const uint8_t *) corrupt, sizeof (check), 0600);

  assert (!crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                             s, SEED_LEN, c, CTX_LEN,
                                             NULL, err, sizeof (err)));
  assert (err[0] != '\0');
  read_file_exact (key_path, check, sizeof (check));
  assert (memcmp (check, corrupt, sizeof (check)) == 0);

  unlink (key_path);
  rmdir (dir);
}

static void
test_symlink_rejected (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char target_path[512], link_path[512];
  char err[256] = { 0 };
  uint8_t target_data[TOT_LEN], check[TOT_LEN], s[SEED_LEN], c[CTX_LEN];
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (target_path, sizeof (target_path), "%s/real-target", dir);
  snprintf (link_path, sizeof (link_path), "%s/crfpmoc-keys", dir);
  memset (target_data, 0x5A, sizeof (target_data));
  write_file_raw (target_path, target_data, sizeof (target_data), 0600);
  assert (symlink (target_path, link_path) == 0);

  assert (!crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                             s, SEED_LEN, c, CTX_LEN,
                                             NULL, err, sizeof (err)));
  read_file_exact (target_path, check, sizeof (target_data));
  assert (memcmp (check, target_data, sizeof (target_data)) == 0);

  unlink (link_path);
  unlink (target_path);
  rmdir (dir);
}

static void
test_unsafe_mode_and_owner_rejected (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char key_path[512];
  char err[256] = { 0 };
  uint8_t raw[TOT_LEN], check[TOT_LEN], s[SEED_LEN], c[CTX_LEN];
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (key_path, sizeof (key_path), "%s/crfpmoc-keys", dir);
  memset (raw, 0x3C, sizeof (raw));
  write_file_raw (key_path, raw, sizeof (raw), 0644);

  assert (!crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                             s, SEED_LEN, c, CTX_LEN,
                                             NULL, err, sizeof (err)));
  assert (strstr (err, "unsafe mode") != NULL);
  read_file_exact (key_path, check, sizeof (raw));
  assert (memcmp (check, raw, sizeof (raw)) == 0);

  /* Tighten mode to 0600, then verify directory-owner mismatch fails in open_keys_dir(). */
  assert (chmod (key_path, 0600) == 0);
  err[0] = '\0';
  assert (!crfpmoc_keys_load_or_create_for_uids (dir, "crfpmoc-keys", me + 1, me,
                                                 s, SEED_LEN, c, CTX_LEN,
                                                 NULL, err, sizeof (err)));
  assert (strstr (err, "Keys directory") != NULL);
  assert (strstr (err, "owned by uid") != NULL);
  read_file_exact (key_path, check, sizeof (raw));
  assert (memcmp (check, raw, sizeof (raw)) == 0);

  /* Directory owner matches, file owner mismatches: must fail in load_keys_from_dirfd(). */
  err[0] = '\0';
  assert (!crfpmoc_keys_load_or_create_for_uids (dir, "crfpmoc-keys", me, me + 1,
                                                 s, SEED_LEN, c, CTX_LEN,
                                                 NULL, err, sizeof (err)));
  assert (strstr (err, "crfpmoc-keys owned by uid") != NULL);
  read_file_exact (key_path, check, sizeof (raw));
  assert (memcmp (check, raw, sizeof (raw)) == 0);

  /* Group-writable directory must also fail closed. */
  assert (chmod (dir, 0770) == 0);
  err[0] = '\0';
  assert (!crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                             s, SEED_LEN, c, CTX_LEN,
                                             NULL, err, sizeof (err)));
  assert (strstr (err, "Keys directory") != NULL);
  assert (strstr (err, "unsafe mode") != NULL);
  assert (chmod (dir, 0700) == 0);

  unlink (key_path);
  rmdir (dir);
}

static void
test_entropy_failure_fails_closed (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char key_path[512];
  char err[256] = { 0 };
  uint8_t s[SEED_LEN], c[CTX_LEN];
  struct stat st;
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (key_path, sizeof (key_path), "%s/crfpmoc-keys", dir);

  assert (!crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                             s, SEED_LEN, c, CTX_LEN,
                                             failing_rng, err, sizeof (err)));
  assert (err[0] != '\0');
  assert (lstat (key_path, &st) < 0 && errno == ENOENT);

  rmdir (dir);
}

static void
test_concurrent_creation_race_preserves_winner (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char err[256] = { 0 };
  uint8_t s[SEED_LEN], c[CTX_LEN], on_disk[TOT_LEN];
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (race_winner_path, sizeof (race_winner_path), "%s/crfpmoc-keys", dir);
  for (size_t i = 0; i < TOT_LEN; i++)
    race_winner_bytes[i] = (uint8_t) (0x42 + i);
  race_injected = false;

  assert (crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                            s, SEED_LEN, c, CTX_LEN,
                                            racing_rng, err, sizeof (err)));
  assert (race_injected);
  assert (memcmp (s, race_winner_bytes, SEED_LEN) == 0);
  assert (memcmp (c, race_winner_bytes + SEED_LEN, CTX_LEN) == 0);

  read_file_exact (race_winner_path, on_disk, TOT_LEN);
  assert (memcmp (on_disk, race_winner_bytes, TOT_LEN) == 0);

  unlink (race_winner_path);
  rmdir (dir);
}

static void
test_fifo_rejected_without_blocking (void)
{
  char dir[] = "/tmp/crfpmoc-test-XXXXXX";
  char fifo_path[512];
  char err[256] = { 0 };
  uint8_t s[SEED_LEN], c[CTX_LEN];
  struct stat st;
  uid_t me = geteuid ();

  make_temp_dir (dir);
  snprintf (fifo_path, sizeof (fifo_path), "%s/crfpmoc-keys", dir);
  assert (mkfifo (fifo_path, 0600) == 0);

  /* Bounded guard: O_NONBLOCK must prevent openat() from blocking on the FIFO. */
  alarm (5);
  assert (!crfpmoc_keys_load_or_create_full (dir, "crfpmoc-keys", me,
                                             s, SEED_LEN, c, CTX_LEN,
                                             NULL, err, sizeof (err)));
  alarm (0);
  assert (err[0] != '\0');
  assert (lstat (fifo_path, &st) == 0 && S_ISFIFO (st.st_mode));

  unlink (fifo_path);
  rmdir (dir);
}

int
main (void)
{
  test_create_and_reload ();
  test_legacy_format_preserved ();
  test_corrupt_size_fails_closed_and_preserves ();
  test_symlink_rejected ();
  test_unsafe_mode_and_owner_rejected ();
  test_entropy_failure_fails_closed ();
  test_concurrent_creation_race_preserves_winner ();
  test_fifo_rejected_without_blocking ();
  puts ("PASS: all 8 crfpmoc key persistence & security tests passed");
  return 0;
}
