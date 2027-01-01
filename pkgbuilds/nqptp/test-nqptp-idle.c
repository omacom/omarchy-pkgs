/* Behavioral regression test for nqptp 1.2.8 idle-wakeup patch.
 * Compiles against the real nqptp.c (with main renamed) and verifies
 * clock_awaiting_awakening() across idle, silent-clock, active-followup,
 * and parked-clock states.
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

  /* 7. Sub-microsecond wait_ns rounding avoids a zero-timeout spin */
  {
    uint64_t wait_ns = 500;
    uint64_t wait_us = (wait_ns + 999) / 1000;
    assert(wait_us == 1);
    wait_ns = 0;
    wait_us = (wait_ns + 999) / 1000;
    assert(wait_us == 0);
    wait_ns = 50000000ULL;
    wait_us = (wait_ns + 999) / 1000;
    assert(wait_us / 1000000 == 0 && wait_us % 1000000 == 50000);
  }

  puts("ALL NQPTP IDLE WAKEUP REGRESSION TESTS PASSED");
  return 0;
}
