// SPDX-License-Identifier: MIT
#include <assert.h>
#include "apple-landing.h"

static void test_geometry(void)
{
	const double widths[] = {104, 122, 135, 156, 160};

	for (unsigned int i = 0; i < sizeof(widths) / sizeof(widths[0]); i++) {
		double w = widths[i];
		struct apple_landing l = {0};
		struct apple_shape wide = apple_shape(3380, 346, 0, 0);
		struct apple_shape finger = apple_shape(1650, 400, 0, 0);

		/* Same hand offset on both sides, well inside the biggest pads. */
		assert(apple_hand_zone(w / 2 - 50, 40, w, 80));
		assert(apple_hand_zone(w / 2 + 50, 40, w, 80));
		assert(!apple_hand_zone(w / 2 + 35, 40, w, 80));
		assert(apple_hand_zone(w / 2 - 27, 6, w, 80));
		assert(!apple_hold_landing(&l, 0, w / 2 + 50, 40, w, 80, finger, 0, false));
		assert(apple_hold_landing(&l, 0, w / 2 + 50, 40, w, 80, wide, 0, false));
		assert(!apple_hold_landing(&l, 8000, w / 2 + 48, 40, w, 80, wide, 0, false));
	}

	/* Raw, independent metric, absent and mirrored axes. */
	assert(apple_shape(2040, 400, 0, 0).wide);
	assert(apple_shape(1020, 400, 100, 0).wide);
	assert(!apple_shape(2039, 400, 200, 0).wide);
	assert(!apple_shape(2500, 400, 300, 0).wide);
	assert(!apple_shape(0, 1359, 0, 100).broad);
	assert(apple_shape(0, 2720, 0, 200).broad);
	assert(!apple_shape(1200, 1200, 100, 100).wide);
	assert(!apple_shape(1200, 1200, 100, 100).broad);
	assert(apple_shape(1360, 1360, 100, 100).broad);
}

int main(void)
{
	test_geometry();
	struct apple_landing s = {0};

	/* 120 x 80 mm. Ordinary strokes, a wide central thumb, a firm
	 * edge contact, and an explicit bypass must not start a hold. */
	assert(!apple_hold_landing(&s, 0, 1, 20, 120, 80, apple_shape(2039, 600, 0, 0), 1, false));
	assert(!apple_hold_landing(&s, 0, 60, 40, 120, 80, apple_shape(5214, 600, 0, 0), 1, false));
	assert(!apple_hold_landing(&s, 0, 118, 5, 120, 80, apple_shape(2230, 600, 0, 0), 21, false));
	assert(!apple_hold_landing(&s, 0, 80, 78, 120, 80, apple_shape(2698, 600, 0, 0), 2, true));

	/* A pressureless pad can still report width. A size-only report
	 * can enter the same hold without any approach measurement. */
	assert(apple_hold_landing(&s, 0, 1, 20, 120, 80, apple_shape(2070, 300, 0, 0), 0, false));
	assert(!apple_hold_landing(&s, 9000, 1, 20, 120, 80, apple_shape(2070, 300, 0, 0), 0, true));
	assert(!apple_hold_landing(&s, 0, 1, 20, 120, 80, apple_shape(0, 1359, 0, 0), 1, false));
	assert(apple_hold_landing(&s, 0, 1, 20, 120, 80, apple_shape(0, 1360, 0, 0), 1, false));
	assert(!apple_hold_landing(&s, 9000, 1, 20, 120, 80, apple_shape(0, 1400, 0, 0), 12, false));

	/* A late palm label, button press or gesture peer returns the
	 * slot to the normal dispatcher, even before the deadline. */
	assert(apple_hold_landing(&s, 0, 110, 14, 120, 80, apple_shape(2698, 600, 0, 0), 2, false));
	assert(apple_hold_landing(&s, 8000, 110, 14, 120, 80, apple_shape(2200, 600, 0, 0), 1, false));
	assert(!apple_hold_landing(&s, 9000, 110, 14, 120, 80, apple_shape(3394, 600, 0, 0), 3, true));
	assert(!s.pending);

	/* A stroke escapes immediately, backtracking noise does not. */
	assert(apple_hold_landing(&s, 10000, 60, 1, 120, 80, apple_shape(2040, 600, 0, 0), 0, false));
	assert(!apple_hold_landing(&s, 18000, 60, 2.25, 120, 80, apple_shape(2100, 600, 0, 0), 1, false));
	assert(apple_hold_landing(&s, 20000, 1, 40, 120, 80, apple_shape(2272, 600, 0, 0), 1, false));
	assert(apple_hold_landing(&s, 28000, 0, 40, 120, 80, apple_shape(2272, 600, 0, 0), 1, false));
	assert(apple_hold_landing(&s, 36000, 2.5, 40, 120, 80, apple_shape(2272, 600, 0, 0), 1, false));
	assert(apple_hold_landing(&s, 51999, 2.5, 40, 120, 80, apple_shape(2272, 600, 0, 0), 1, false));
	assert(!apple_hold_landing(&s, 52000, 2.5, 40, 120, 80, apple_shape(2272, 600, 0, 0), 1, false));
	assert(!s.pending);

	/* Reject jitter, a single jump, slow drift and direction reversals. */
	struct apple_typing t;
#define stroke(start, us, x, width, touch, palm) \
	apple_typing_stroke(&t, start, us, x, 10, apple_shape(width, touch, 0, 0), palm, true, false)
	assert(!stroke(true, 0, 0, 0, 200, false));
	assert(!stroke(false, 8000, 5, 0, 200, false));
	assert(!stroke(false, 16000, 5.1, 0, 200, false));
	assert(!stroke(false, 24000, 5.0, 0, 200, false));
	assert(!stroke(false, 200000, 6, 0, 200, false));
	assert(!stroke(false, 260000, 7, 0, 200, false));
	assert(!stroke(false, 320000, 8, 0, 200, false));
	assert(!stroke(false, 380000, 9, 0, 200, false));
	assert(!stroke(false, 388000, 8, 0, 200, false));
	assert(!stroke(false, 396000, 10, 0, 200, false));
	assert(!stroke(false, 404000, 12, 0, 200, false));

	/* A rolling hand stays guarded throughout active typing. */
	for (int i = 0; i < 3; i++) {
		assert(!stroke(true, 0, 0, 0, 200, false));
		assert(!stroke(false, 8000, 1, i == 0 ? 2040 : 0,
			       i == 1 ? 1360 : 200, i == 2));
		assert(!stroke(false, 16000, 2, 0, 200, false));
		assert(!stroke(false, 24000, 3, 0, 200, false));
	}

	assert(!stroke(true, 0, 0, 0, 200, false));
	assert(!stroke(false, 8000, 1, 0, 200, false));
	assert(!stroke(false, 16000, 2, 0, 200, false));
	assert(stroke(false, 24000, 2.5, 0, 200, false));
	/* Tool width alone requires stronger evidence during typing. */
	assert(!stroke(true, 0, 0, 2220, 200, false));
	for (int i = 1; i < 5; i++)
		assert(!stroke(false, i * 8000, i, 2220, 200, false));
	assert(stroke(false, 40000, 5, 2220, 200, false));

	/* A broad patch can recover slowly after the timeout. A real
	 * palm cannot. No movement from the typing interval carries over. */
	for (int palm = 0; palm <= 1; palm++) {
		assert(!stroke(true, 0, 0, 0, 1400, palm));
		for (int i = 1; i <= 6; i++)
			assert(!stroke(false, i * 8000, i, 0, 1400, false));
		for (int i = 0; i <= 5; i++)
			assert(apple_typing_stroke(&t, false, 500000 + i * 90000,
						   6 + 0.5 * i, 10, apple_shape(0, 1400, 0, 0), false,
						   false, false) == (!palm && i == 5));
	}
#undef stroke
}
