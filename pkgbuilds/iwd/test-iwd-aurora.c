/*
 * Regression tests for iwd Aurora patches:
 *  - 0101: NL80211_EXT_FEATURE_OWE_OFFLOAD UAPI index and wiphy bitmap bounds
 *  - 0002: ie_validate_he_capabilities() reads PHY Capabilities byte 0
 *  - 0004: ie_parse_fast_bss_transition() rejects uint8_t subelement length wrap
 */
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "linux/nl80211.h"
#include "src/ie.h"

_Static_assert(NL80211_EXT_FEATURE_SECURE_NAN == 63,
               "NL80211_EXT_FEATURE_SECURE_NAN index mismatch");
_Static_assert(NL80211_EXT_FEATURE_AUTH_AND_DEAUTH_RANDOM_TA == 64,
               "NL80211_EXT_FEATURE_AUTH_AND_DEAUTH_RANDOM_TA index mismatch");
_Static_assert(NL80211_EXT_FEATURE_OWE_OFFLOAD == 65,
               "NL80211_EXT_FEATURE_OWE_OFFLOAD index mismatch");
_Static_assert(NL80211_EXT_FEATURE_OWE_OFFLOAD_AP == 66,
               "NL80211_EXT_FEATURE_OWE_OFFLOAD_AP index mismatch");
_Static_assert(((NUM_NL80211_EXT_FEATURES + 7) / 8) * 8 > NL80211_EXT_FEATURE_OWE_OFFLOAD,
               "ext_features bitmap too small for NL80211_EXT_FEATURE_OWE_OFFLOAD");

#define CHECK(cond, msg)                                        \
    do {                                                        \
        if (!(cond)) {                                          \
            fprintf(stderr, "FAIL: %s\n", msg);                 \
            return 1;                                           \
        }                                                       \
    } while (0)

static int test_he_capabilities_channel_width_byte0(void)
{
    uint8_t ie[30];

    /* 22-byte IE with B1 (40/80 MHz) + B2 (160 MHz) set in PHY Cap byte 0 (ptr + 6):
     * requires 26 bytes for the 160 MHz MCS table, so 22 bytes must be rejected. */
    memset(ie, 0, sizeof(ie));
    ie[6] = (uint8_t)((1u << 2) | (1u << 3)); /* bit_field(byte, 1, 7) -> bits 1 and 2 */
    CHECK(!ie_validate_he_capabilities(ie, 22),
          "truncated 160 MHz HE Capabilities (byte 0) was accepted");
    CHECK(ie_validate_he_capabilities(ie, 26),
          "valid 26-byte 160 MHz HE Capabilities was rejected");

    /* 22-byte IE with bits set only in PHY Cap byte 1 (ptr + 7), not byte 0:
     * must be accepted (proving byte 0, not byte 1, is inspected). */
    memset(ie, 0, sizeof(ie));
    ie[7] = (uint8_t)((1u << 2) | (1u << 3));
    CHECK(ie_validate_he_capabilities(ie, 22),
          "valid 80 MHz HE Capabilities with byte 1 bits set was rejected");

    printf("PASS: test_he_capabilities_channel_width_byte0\n");
    return 0;
}

static int test_fte_subelement_underflow(void)
{
    /* FTE payload: MIC control (2) + MIC (16) + ANonce (32) + SNonce (32) = 82 bytes */
    uint8_t bad_fte[2 + 82 + 4];
    uint8_t good_fte[2 + 82 + 8];
    struct ie_tlv_iter iter;
    struct ie_ft_info info;

    memset(bad_fte, 0, sizeof(bad_fte));
    bad_fte[0] = IE_TYPE_FAST_BSS_TRANSITION;
    bad_fte[1] = 82 + 4;
    /* Subelement id=1 (R1KH-ID) with subelem_len=250 exceeding remaining 2 bytes */
    bad_fte[2 + 82] = 1;
    bad_fte[2 + 83] = 250;

    ie_tlv_iter_init(&iter, bad_fte, sizeof(bad_fte));
    CHECK(ie_tlv_iter_next(&iter), "bad FTE TLV iter init failed");
    CHECK(ie_parse_fast_bss_transition(&iter, 16, &info) == -EINVAL,
          "oversized FTE subelement did not return -EINVAL");

    /* Also test unknown subelement with subelem_len > remaining len - 2 */
    bad_fte[2 + 82] = 99;
    bad_fte[2 + 83] = 250;
    ie_tlv_iter_init(&iter, bad_fte, sizeof(bad_fte));
    CHECK(ie_tlv_iter_next(&iter), "bad unknown FTE TLV iter init failed");
    CHECK(ie_parse_fast_bss_transition(&iter, 16, &info) == -EINVAL,
          "oversized unknown FTE subelement did not return -EINVAL");

    /* Valid FTE with 6-byte R1KH-ID subelement */
    memset(good_fte, 0, sizeof(good_fte));
    good_fte[0] = IE_TYPE_FAST_BSS_TRANSITION;
    good_fte[1] = 82 + 8;
    good_fte[2 + 82] = 1;
    good_fte[2 + 83] = 6;
    good_fte[2 + 84] = 0x11;
    good_fte[2 + 89] = 0x66;

    ie_tlv_iter_init(&iter, good_fte, sizeof(good_fte));
    CHECK(ie_tlv_iter_next(&iter), "good FTE TLV iter init failed");
    CHECK(ie_parse_fast_bss_transition(&iter, 16, &info) == 0 &&
          info.r1khid_present && info.r1khid[0] == 0x11 && info.r1khid[5] == 0x66,
          "valid FTE subelement failed to parse");

    printf("PASS: test_fte_subelement_underflow\n");
    return 0;
}

int main(void)
{
    int failed = 0;
    printf("PASS: nl80211_owe_offload_uapi_constants (OWE_OFFLOAD=%d)\n",
           NL80211_EXT_FEATURE_OWE_OFFLOAD);
    failed += test_he_capabilities_channel_width_byte0();
    failed += test_fte_subelement_underflow();
    if (failed) {
        fprintf(stderr, "FAILED: %d test(s)\n", failed);
        return 1;
    }
    printf("ALL IWD AURORA REGRESSION TESTS PASSED\n");
    return 0;
}
