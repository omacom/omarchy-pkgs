/* Behavioral regression test for nqptp 1.2.8 idle-wakeup patch.
 * Compiles against the real nqptp.c (with main renamed) and verifies
 * clock_awaiting_awakening() and compute_select_timeout() across idle,
 * silent-clock, active-followup, parked-clock, and sub-microsecond wait cases.
 */
#include <assert.h>
#include <stdio.h>
#include <string.h>

#define main nqptp_orig_main
#include "nqptp.c"
#undef main

int main(void) {
  memset(clocks_private, 0, sizeof(clocks_private));

  /* 1. Empty table: no clock awaits awakening -> select() sleeps with NULL timeout */
  assert(clock_awaiting_awakening() == 0);

  /* 2. Fewer than 3 announces without follow-up: still idle */
  clocks_private[0].announcements_without_followups = 2;
  clocks_private[0].follow_up_number = 0;
  assert(clock_awaiting_awakening() == 0);

  /* 3. Exactly 3 announces and follow_up_number == 0: must awaken */
  clocks_private[0].announcements_without_followups = 3;
  clocks_private[0].follow_up_number = 0;
  assert(clock_awaiting_awakening() == 1);

  /* 4. Clock already has follow-ups: broadcasting_task() does not ping it */
  clocks_private[0].follow_up_number = 1;
  assert(clock_awaiting_awakening() == 0);

  /* 5. Parked clock (count == 4 after awakening sequence): back to idle sleep */
  clocks_private[0].follow_up_number = 0;
  clocks_private[0].announcements_without_followups = 4;
  assert(clock_awaiting_awakening() == 0);

  /* 6. Last slot in table (MAX_CLOCKS - 1) is scanned */
  clocks_private[MAX_CLOCKS - 1].announcements_without_followups = 3;
  clocks_private[MAX_CLOCKS - 1].follow_up_number = 0;
  assert(clock_awaiting_awakening() == 1);

  /* 7. Daemon timeout helper rounds sub-microsecond remainders up */
  {
    struct timeval tv;
    struct timeval *res;

    res = compute_select_timeout(1000000ULL, 1000500ULL, &tv);
    assert(res == &tv && tv.tv_sec == 0 && tv.tv_usec == 1);

    res = compute_select_timeout(1000000ULL, 1000001ULL, &tv);
    assert(res == &tv && tv.tv_sec == 0 && tv.tv_usec == 1);

    res = compute_select_timeout(1000000ULL, 1001000ULL, &tv);
    assert(res == &tv && tv.tv_sec == 0 && tv.tv_usec == 1);

    res = compute_select_timeout(1000000ULL, 1001001ULL, &tv);
    assert(res == &tv && tv.tv_sec == 0 && tv.tv_usec == 2);

    res = compute_select_timeout(1000000ULL, 1000000ULL, &tv);
    assert(res == &tv && tv.tv_sec == 0 && tv.tv_usec == 0);

    res = compute_select_timeout(1000500ULL, 1000000ULL, &tv);
    assert(res == &tv && tv.tv_sec == 0 && tv.tv_usec == 0);

    res = compute_select_timeout(1000000ULL, 51000000ULL, &tv);
    assert(res == &tv && tv.tv_sec == 0 && tv.tv_usec == 50000);

    res = compute_select_timeout(1000000ULL, 1501000500ULL, &tv);
    assert(res == &tv && tv.tv_sec == 1 && tv.tv_usec == 500001);
  }

  puts("ALL NQPTP IDLE WAKEUP REGRESSION TESTS PASSED");
  return 0;
}
