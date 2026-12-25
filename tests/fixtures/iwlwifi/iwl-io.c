// SPDX-License-Identifier: GPL-2.0 OR BSD-3-Clause
// Excerpt of drivers/net/wireless/intel/iwlwifi/iwl-io.c from Linux 7.3.10.

int iwl_poll_prph_bit(struct iwl_trans *trans, u32 addr,
		      u32 bits, u32 mask, int timeout)
{
	int t = 0;

	do {
		if ((iwl_read_prph(trans, addr) & mask) == (bits & mask))
			return 0;
		udelay(IWL_POLL_INTERVAL);
		t += IWL_POLL_INTERVAL;
	} while (t < timeout);

	return -ETIMEDOUT;
}
