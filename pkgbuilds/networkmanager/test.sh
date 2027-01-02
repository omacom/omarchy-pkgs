#!/usr/bin/env bash
# Self-contained behavioral regression tests for the networkmanager aarch64
# shadow patches (0002, 0003, 0101, 0102, 0103). Stages minimal upstream
# NetworkManager 1.58.1 excerpts in a temporary directory (read-only /workspace
# safe, zero network), applies the real checked-in patches with --fuzz=0,
# compiles the patched C code with gcc -Wall -Wextra -Werror, and verifies
# every patched behavior and edge case.
set -euo pipefail

pkg_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

mkdir -p \
  "$scratch/src/n-dhcp4/src" \
  "$scratch/src/core/dhcp" \
  "$scratch/src/core/devices/wifi"

# 1. Upstream 1.58.1 excerpts matching the exact hunks of 0002, 0003, 0101, 0102, 0103.
cat >"$scratch/src/n-dhcp4/src/meson.build" <<'__MESON__'
test_connection = executable('test-connection', ['test-connection.c'], dependencies: libndhcp4_dep)
test('Connection Handling', test_connection)

test_message = executable('test-message', ['test-message.c'], dependencies: libndhcp4_dep)
test('Message Handling', test_message)

test_run_client = executable('test-run-client', ['test-run-client.c'], dependencies: libndhcp4_dep)
test('Client Runner', test_run_client, args: ['--test'])

__MESON__

cat >"$scratch/src/n-dhcp4/src/n-dhcp4-c-probe.c" <<'__NDHCP4_PROBE__'
static int n_dhcp4_client_probe_transition_offer(NDhcp4ClientProbe *probe, NDhcp4Incoming *message_take) {
        _c_cleanup_(n_dhcp4_incoming_freep) NDhcp4Incoming *message = message_take;
        _c_cleanup_(n_dhcp4_client_lease_unrefp) NDhcp4ClientLease *lease = NULL;
        NDhcp4CEventNode *node;
        int r;

        switch (probe->state) {
        case N_DHCP4_CLIENT_PROBE_STATE_SELECTING:

                r = n_dhcp4_client_probe_raise(probe,
                                               &node,
                                               N_DHCP4_CLIENT_EVENT_OFFER);
                if (r)
                        return r;

                r = n_dhcp4_client_lease_new(&lease, message);
                if (r)
                        return r;

                message = NULL; /* consumed */

                n_dhcp4_client_lease_link(lease, probe);

                node->event.offer.lease = n_dhcp4_client_lease_ref(lease);

                break;

        default:
                break;
        }

        return 0;
}

static int n_dhcp4_client_probe_transition_ack(NDhcp4ClientProbe *probe, NDhcp4Incoming *message_take) {
        _c_cleanup_(n_dhcp4_incoming_freep) NDhcp4Incoming *message = message_take;
        _c_cleanup_(n_dhcp4_client_lease_unrefp) NDhcp4ClientLease *lease = NULL;
        NDhcp4CEventNode *node;
        struct in_addr client = {};
        struct in_addr server = {};
        int r;

        switch (probe->state) {
        case N_DHCP4_CLIENT_PROBE_STATE_REBINDING:
                n_dhcp4_incoming_get_yiaddr(message, &client);

                r = n_dhcp4_incoming_query_server_identifier(message, &server);
                if (r)
                        return r;
                r = n_dhcp4_c_connection_connect(&probe->connection, &client, &server);
                if (r)
                        return r;
                /* fall-through */
        case N_DHCP4_CLIENT_PROBE_STATE_RENEWING:

                r = n_dhcp4_client_probe_raise(probe,
                                               &node,
                                               N_DHCP4_CLIENT_EVENT_EXTENDED);
                if (r)
                        return r;

                r = n_dhcp4_client_lease_new(&lease, message);
                if (r)
                        return r;

                message = NULL; /* consumed */

                n_dhcp4_client_lease_link(lease, probe);

                node->event.extended.lease = n_dhcp4_client_lease_ref(lease);
                n_dhcp4_client_lease_unref(probe->current_lease);
                probe->current_lease = n_dhcp4_client_lease_ref(lease);
                probe->state = N_DHCP4_CLIENT_PROBE_STATE_BOUND;
                n_dhcp4_client_lease_get_yiaddr(lease, &probe->last_address);
                probe->ns_nak_restart_delay = 0;
                break;

        case N_DHCP4_CLIENT_PROBE_STATE_REQUESTING:
        case N_DHCP4_CLIENT_PROBE_STATE_REBOOTING:

                r = n_dhcp4_client_probe_raise(probe,
                                               &node,
                                               N_DHCP4_CLIENT_EVENT_GRANTED);
                if (r)
                        return r;

                r = n_dhcp4_client_lease_new(&lease, message);
                if (r)
                        return r;

                message = NULL; /* consumed */

                n_dhcp4_client_lease_link(lease, probe);

                node->event.granted.lease = n_dhcp4_client_lease_ref(lease);
                probe->current_lease = n_dhcp4_client_lease_ref(lease);
                probe->state = N_DHCP4_CLIENT_PROBE_STATE_GRANTED;
                probe->ns_nak_restart_delay = 0;
                break;

        default:
                break;
        }

        return 0;
}
__NDHCP4_PROBE__

cat >"$scratch/src/core/dhcp/nm-dhcp-client.c" <<'__DHCP_CLIENT__'
static void
_nm_dhcp_client_notify(NMDhcpClient *self, int client_event_type)
{
    NMDhcpClientPrivate *priv = NM_DHCP_CLIENT_GET_PRIVATE(self);

    nm_l3_config_data_reset(&priv->l3cd_curr, priv->l3cd_next);
    priv->l3cfg_notify.wait_ipv6_dad = FALSE;

    if (client_event_type == NM_DHCP_CLIENT_EVENT_TYPE_BOUND && priv->l3cd_curr
        && nm_l3_config_data_get_num_addresses(priv->l3cd_curr, priv->config.addr_family) > 0)
        priv->l3cfg_notify.wait_dhcp_commit = TRUE;
    else
        priv->l3cfg_notify.wait_dhcp_commit = FALSE;
}

static void
l3_cfg_notify_cb(NMDhcpClient *self)
{
    NMDhcpClientPrivate *priv = NM_DHCP_CLIENT_GET_PRIVATE(self);
    GPtrArray           *tentative = NULL;
    char                 str[64];
    unsigned             i;

            ipv6_tentative_addr_check(self, &tentative, NULL, NULL);
            if (tentative) {
                priv->l3cfg_notify.wait_ipv6_dad = TRUE;
                priv->v6.dad_timeout_source =
                    nm_g_timeout_add_seconds_source(30, ipv6_dad_timeout, self);
                for (i = 0; i < tentative->len; i++) {
                    _LOGD("wait DAD for address %s",
                          nm_platform_ip6_address_to_string(tentative->pdata[i], str, sizeof(str)));
                }
            } else {
                priv->l3cfg_notify.wait_ipv6_dad = FALSE;
                nm_clear_g_source_inst(&priv->v6.dad_timeout_source);
            }
}
__DHCP_CLIENT__

cat >"$scratch/src/core/nm-manager.c" <<'__NM_MANAGER__'
static void
wake_loop_excerpt(NMManager *self)
{
    NMManagerPrivate *priv = NM_MANAGER_GET_PRIVATE(self);
    NMDevice         *device;

            c_list_for_each_entry (device, &priv->devices_lst_head, devices_lst) {
                if (nm_device_is_software(device))
                    continue;

                /* Belatedly take down Wake-on-LAN devices; ideally we wouldn't have to do this
                 * but for now it's the only way to make sure we re-check their connectivity.
                 */
                if (device_is_wake_on_lan(priv->platform, device))
                    nm_device_set_unmanaged_by_flags(device,
                                                     NM_UNMANAGED_MANAGER_DISABLED,
                                                     NM_UNMAN_FLAG_OP_SET_UNMANAGED,
                                                     NM_DEVICE_STATE_REASON_SLEEPING);

                /* Check if the device is unmanaged but the state transition is still pending. */
                if (!nm_device_get_managed(device, FALSE)
                    && nm_device_get_state(device) != NM_DEVICE_STATE_UNMANAGED) {
                    nm_device_state_changed(device,
                                            NM_DEVICE_STATE_UNMANAGED,
                                            NM_DEVICE_STATE_REASON_SLEEPING);
                }
            }
}
__NM_MANAGER__

cat >"$scratch/src/core/devices/wifi/nm-device-iwd.c" <<'__NM_DEVICE_IWD__'
typedef struct {
    NMIwdManager                 *manager;
    GDBusProxy                   *dbus_station_proxy;
    CList                         aps_lst_head;
    NMWifiAP                     *current_ap;
    GCancellable                 *cancellable;
    NMActRequestGetSecretsCallId *wifi_secrets_id;
    guint                         periodic_scan_id;
    guint                         periodic_update_id;
    bool                          enabled : 1;
    bool                          can_scan : 1;
    bool                          nm_autoconnect : 1;
    bool                          iwd_autoconnect : 1;
    bool                          scanning : 1;
    bool                          scan_requested : 1;
    bool                          act_mode_switch : 1;
    bool                          secrets_failed : 1;
    bool                          networks_requested : 1;
    bool                          networks_changed : 1;
    bool                          assuming : 1;
    guint                         assumed_ac_timeout;
} NMDeviceIwdPrivate;

struct _NMDeviceIwd {
    NMDevice           parent;
    NMDeviceIwdPrivate priv;
};

/*****************************************************************************/

static void schedule_periodic_scan(NMDeviceIwd *self, gboolean initial_scan);

static gboolean check_scanning_prohibited(NMDeviceIwd *self, gboolean periodic);

static void
get_ordered_networks_cb(GObject *source, GAsyncResult *res, gpointer user_data)
{
    NMDeviceIwd        *self = user_data;
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);
    gboolean            changed = TRUE;
    (void) source;
    (void) res;

    if (changed) {
        if (!priv->iwd_autoconnect)
            nm_device_recheck_auto_activate_schedule(NM_DEVICE(self));

        nm_device_recheck_available_connections(NM_DEVICE(self));
    }
}

static void
cleanup_association_attempt(NMDeviceIwd *self, gboolean disconnect)
{
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);

    set_current_ap(self, NULL, TRUE);
    nm_clear_g_source(&priv->periodic_update_id);
    nm_clear_g_source(&priv->assumed_ac_timeout);

    if (disconnect && priv->dbus_station_proxy)
        send_disconnect(self);
}

static gboolean
can_auto_connect(NMDevice *device, NMSettingsConnection *sett_conn, char **specific_object)
{
    NMDeviceIwd        *self       = NM_DEVICE_IWD(device);
    NMDeviceIwdPrivate *priv       = NM_DEVICE_IWD_GET_PRIVATE(self);
    NMConnection       *connection = nm_settings_connection_get_connection(sett_conn);
    guint64             timestamp  = 0;
    (void) specific_object;

    /* Don't autoconnect to networks that have been tried at least once
     * but haven't been successful, since these are often accidental choices
     * from the menu and the user may not know the password.
     */
    if (nm_settings_connection_get_timestamp(sett_conn, &timestamp)) {
        if (timestamp == 0)
            return FALSE;
    }

    return TRUE;
}

static void
wifi_secrets_get_one(NMDeviceIwd *self, void *invocation)
{
    (void) self;
    (void) invocation;
    nm_act_request_get_secrets(NULL, TRUE, NULL, 0, NULL, NULL,
                                                       nm_utils_user_data_pack(self, invocation));
}

static void
network_connect_cb(GObject *source, GAsyncResult *res, gpointer user_data)
{
    NMDeviceIwd        *self       = user_data;
    NMDevice           *device     = NM_DEVICE(self);
    NMDeviceIwdPrivate *priv       = NM_DEVICE_IWD_GET_PRIVATE(self);
    NMConnection       *connection = nm_device_get_applied_connection(device);
    NMDeviceStateReason reason     = NM_DEVICE_STATE_REASON_SUPPLICANT_FAILED;
    const char         *dbus_error = test_dbus_error;
    (void) source;
    (void) res;

        if (nm_streq0(dbus_error, "net.connman.iwd.Failed")) {
            /* If secrets were wrong, we'd be getting a net.connman.iwd.Failed */
            reason = NM_DEVICE_STATE_REASON_NO_SECRETS;
        } else if (nm_streq0(dbus_error, "net.connman.iwd.Aborted") && priv->secrets_failed) {
            /* If agent call was cancelled we'd be getting a net.connman.iwd.Aborted */
            reason = NM_DEVICE_STATE_REASON_NO_SECRETS;
        }

    nm_device_state_changed(device, NM_DEVICE_STATE_FAILED, reason);
}

static void
initial_check_assume(NMDeviceIwd *self)
{
    NMWifiAP *ap = NULL;
    assume_connection(self, ap);
}

static NMActStageReturn
act_stage1_prepare(NMDevice *device, NMDeviceStateReason *out_failure_reason)
{
    NMDeviceIwd        *self       = NM_DEVICE_IWD(device);
    NMDeviceIwdPrivate *priv       = NM_DEVICE_IWD_GET_PRIVATE(self);
    NMActRequest       *req        = nm_device_get_act_request(device);
    NMConnection       *connection = nm_act_request_get_applied_connection(req);
    NMSettingWireless  *s_wireless = nm_connection_get_setting_wireless(connection);
    NMWifiAP           *ap         = NULL;
    const char         *ap_path;

    if (0)
        goto add_new;

    ap_path = nm_active_connection_get_specific_object(NM_ACTIVE_CONNECTION(req));
    ap      = ap_path ? nm_wifi_ap_lookup_for_device(NM_DEVICE(self), ap_path) : NULL;
    if (ap) {
        set_current_ap(self, ap, TRUE);
        return NM_ACT_STAGE_RETURN_SUCCESS;
    }

    ap = nm_wifi_aps_find_first_compatible(&priv->aps_lst_head, connection);
    if (ap) {
        nm_active_connection_set_specific_object(NM_ACTIVE_CONNECTION(req),
                                                 nm_dbus_object_get_path(NM_DBUS_OBJECT(ap)));
        set_current_ap(self, ap, TRUE);
        return NM_ACT_STAGE_RETURN_SUCCESS;
    }

    /* In infrastructure mode the specific object should be set by now except
     * for a first-time connection to a hidden network.  If a hidden network is
     * a Known Network it should still have been in the AP list.
     */
    if (!nm_setting_wireless_get_hidden(s_wireless)
        || is_connection_known_network(priv->manager, connection))
        return NM_ACT_STAGE_RETURN_FAILURE;

add_new:
    /* If the user is trying to connect to an AP that NM doesn't yet know about
     * (hidden network or something) or starting a Hotspot, create a fake AP
     * from the security settings in the connection.  This "fake" AP gets used
     */
    return NM_ACT_STAGE_RETURN_SUCCESS;
}

static NMActStageReturn
act_stage2_config(NMDevice *device)
{
    NMDeviceIwd        *self = NM_DEVICE_IWD(device);
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);
    NMWifiAP           *ap   = priv->current_ap;

        if (0) {
            goto out_fail;
        }

        priv->secrets_failed = FALSE;

        if (nm_wifi_ap_get_fake(ap)) {
            gs_free char *ssid = NULL;
            (void) ssid;
        }
    return NM_ACT_STAGE_RETURN_SUCCESS;
out_fail:
    return NM_ACT_STAGE_RETURN_FAILURE;
}

static void
device_state_changed(NMDevice           *device,
                     NMDeviceState       new_state,
                     NMDeviceState       old_state,
                     NMDeviceStateReason reason)
{
    NMDeviceIwd        *self = NM_DEVICE_IWD(device);
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);
    NMSettingWireless  *s_wireless;
    const char         *mode;

    switch (new_state) {
    case NM_DEVICE_STATE_UNMANAGED:
        break;
    default:
        break;
    }
    (void) priv;
    (void) old_state;
    (void) reason;
    (void) s_wireless;
    (void) mode;
}

static gboolean
nm_device_iwd_agent_query(NMDeviceIwd *self)
{
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);
    if (priv->current_ap) {
        /* Otherwise handle as usual */
    }

    /* Normally for PSK networks require new secret every time IWD asks for
     * it.  IWD only queries us if it has not saved the PSK (e.g. by policy)
     * or a previous attempt has failed with current secrets so it wants a
     */
    return TRUE;
}

static void
nm_device_iwd_network_add_remove(NMDeviceIwd *self, GDBusProxy *network, bool add)
{
    NMDeviceIwdPrivate *priv    = NM_DEVICE_IWD_GET_PRIVATE(self);
    NMWifiAP           *ap      = NULL;
    gboolean            recheck = TRUE;
    (void) network;

    if (add && !ap) {
        ap = ap_from_network(self);
        if (!ap)
            return;

        ap_add_remove(self, TRUE, ap, recheck);
        g_object_unref(ap);
        priv->networks_changed |= !recheck;
        return;
    }
}

static void
dispose(GObject *object)
{
    NMDeviceIwd        *self = NM_DEVICE_IWD(object);
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);

    nm_clear_g_cancellable(&priv->cancellable);

    g_signal_handlers_disconnect_by_func(self, autoconnect_changed, self);
    nm_device_iwd_set_dbus_object(self, NULL);
}
__NM_DEVICE_IWD__

for p in \
  0002-n-dhcp4-probe-only-raise-lease-events-once-the-lease-is-valid.patch \
  0003-dhcp-fix-use-after-free-after-repeated-DHCPv6-leases-with-DAD-pending.patch \
  0101-manager-keep-wake-on-lan-devices-that-are-still-activated-after-wake.patch \
  0102-iwd-wait-for-the-first-scan-instead-of-failing-an-activation.patch \
  0103-iwd-retry-a-known-network-after-a-failed-connect.patch; do
  if ! patch_out=$(patch -d "$scratch" -Np1 --fuzz=0 --no-backup-if-mismatch -i "$pkg_dir/$p" 2>&1); then
    printf '%s\n' "$patch_out" >&2
    exit 1
  fi
done

# 2. Behavioral harness for 0002 (CVE-2026-132787: DHCPv4 probe lease validation)
cat >"$scratch/test_0002.c" <<'__TEST_0002__'
#include <assert.h>
#include <netinet/in.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define _c_cleanup_(fn) __attribute__((__cleanup__(fn)))

enum {
    N_DHCP4_CLIENT_PROBE_STATE_INIT,
    N_DHCP4_CLIENT_PROBE_STATE_SELECTING,
    N_DHCP4_CLIENT_PROBE_STATE_REQUESTING,
    N_DHCP4_CLIENT_PROBE_STATE_REBOOTING,
    N_DHCP4_CLIENT_PROBE_STATE_BOUND,
    N_DHCP4_CLIENT_PROBE_STATE_GRANTED,
    N_DHCP4_CLIENT_PROBE_STATE_RENEWING,
    N_DHCP4_CLIENT_PROBE_STATE_REBINDING,
};

enum {
    N_DHCP4_CLIENT_EVENT_OFFER = 1,
    N_DHCP4_CLIENT_EVENT_GRANTED,
    N_DHCP4_CLIENT_EVENT_EXTENDED,
};

typedef struct {
    int valid_lease;
    int freed;
} NDhcp4Incoming;

typedef struct {
    NDhcp4Incoming *message;
    int             refs;
} NDhcp4ClientLease;

typedef struct {
    int event_type;
    struct {
        struct { NDhcp4ClientLease *lease; } offer;
        struct { NDhcp4ClientLease *lease; } granted;
        struct { NDhcp4ClientLease *lease; } extended;
    } event;
} NDhcp4CEventNode;

typedef struct {
    int                state;
    int                connection;
    NDhcp4ClientLease *current_lease;
    struct in_addr     last_address;
    int                ns_nak_restart_delay;
    int                raised_count;
    int                connect_count;
    NDhcp4CEventNode   last_event;
} NDhcp4ClientProbe;

static void n_dhcp4_incoming_freep(NDhcp4Incoming **p) {
    if (*p) { (*p)->freed++; *p = NULL; }
}
static NDhcp4ClientLease *n_dhcp4_client_lease_ref(NDhcp4ClientLease *l) {
    if (l) l->refs++;
    return l;
}
static void n_dhcp4_client_lease_unref(NDhcp4ClientLease *l) {
    if (l && --l->refs == 0) free(l);
}
static void n_dhcp4_client_lease_unrefp(NDhcp4ClientLease **p) {
    if (*p) { n_dhcp4_client_lease_unref(*p); *p = NULL; }
}
static int n_dhcp4_client_lease_new(NDhcp4ClientLease **out, NDhcp4Incoming *msg) {
    if (!msg->valid_lease) return -22;
    NDhcp4ClientLease *l = calloc(1, sizeof(*l));
    l->message = msg;
    l->refs = 1;
    *out = l;
    return 0;
}
static void n_dhcp4_client_lease_link(NDhcp4ClientLease *l, NDhcp4ClientProbe *p) {
    (void) l; (void) p;
}
static void n_dhcp4_client_lease_get_yiaddr(NDhcp4ClientLease *l, struct in_addr *a) {
    (void) l; a->s_addr = 0x01020304;
}
static void n_dhcp4_incoming_get_yiaddr(NDhcp4Incoming *m, struct in_addr *a) {
    (void) m; a->s_addr = 0x01020304;
}
static int n_dhcp4_incoming_query_server_identifier(NDhcp4Incoming *m, struct in_addr *s) {
    (void) m; s->s_addr = 0x0a000001; return 0;
}
static int n_dhcp4_c_connection_connect(int *c, const struct in_addr *cl, const struct in_addr *sv) {
    (void) cl; (void) sv;
    NDhcp4ClientProbe *p = (NDhcp4ClientProbe *)((char *)c - __builtin_offsetof(NDhcp4ClientProbe, connection));
    p->connect_count++;
    return 0;
}
static int n_dhcp4_client_probe_raise(NDhcp4ClientProbe *p, NDhcp4CEventNode **nodep, int ev) {
    p->raised_count++;
    p->last_event = (NDhcp4CEventNode){ .event_type = ev };
    *nodep = &p->last_event;
    return 0;
}

#include "src/n-dhcp4/src/n-dhcp4-c-probe.c"

int main(void) {
    NDhcp4ClientProbe p = {0};
    NDhcp4Incoming bad = { .valid_lease = 0 };
    NDhcp4Incoming good = { .valid_lease = 1 };

    /* Malformed OFFER must NOT queue an OFFER event with NULL lease. */
    p.state = N_DHCP4_CLIENT_PROBE_STATE_SELECTING;
    assert(n_dhcp4_client_probe_transition_offer(&p, &bad) < 0);
    assert(p.raised_count == 0);
    assert(bad.freed == 1);

    /* Valid OFFER raises OFFER with non-NULL lease. */
    assert(n_dhcp4_client_probe_transition_offer(&p, &good) == 0);
    assert(p.raised_count == 1);
    assert(p.last_event.event_type == N_DHCP4_CLIENT_EVENT_OFFER);
    assert(p.last_event.event.offer.lease != NULL);
    n_dhcp4_client_lease_unref(p.last_event.event.offer.lease);

    /* Malformed ACK in REQUESTING must NOT queue GRANTED. */
    p = (NDhcp4ClientProbe){ .state = N_DHCP4_CLIENT_PROBE_STATE_REQUESTING };
    bad.freed = 0;
    assert(n_dhcp4_client_probe_transition_ack(&p, &bad) < 0);
    assert(p.raised_count == 0);
    assert(bad.freed == 1);

    /* Malformed ACK in REBINDING must NOT connect or queue EXTENDED. */
    p = (NDhcp4ClientProbe){ .state = N_DHCP4_CLIENT_PROBE_STATE_REBINDING };
    bad.freed = 0;
    assert(n_dhcp4_client_probe_transition_ack(&p, &bad) < 0);
    assert(p.connect_count == 0);
    assert(p.raised_count == 0);

    /* Valid ACK in REBINDING creates lease, connects, and raises EXTENDED. */
    p = (NDhcp4ClientProbe){ .state = N_DHCP4_CLIENT_PROBE_STATE_REBINDING };
    good.freed = 0;
    assert(n_dhcp4_client_probe_transition_ack(&p, &good) == 0);
    assert(p.connect_count == 1);
    assert(p.raised_count == 1);
    assert(p.last_event.event_type == N_DHCP4_CLIENT_EVENT_EXTENDED);
    assert(p.last_event.event.extended.lease != NULL);
    assert(p.state == N_DHCP4_CLIENT_PROBE_STATE_BOUND);
    n_dhcp4_client_lease_unref(p.last_event.event.extended.lease);
    n_dhcp4_client_lease_unref(p.current_lease);

    puts("PASS: 0002 CVE-2026-132787 DHCPv4 probe lease validation");
    return 0;
}
__TEST_0002__

# 3. Behavioral harness for 0003 (CVE-2026-135229: DHCPv6 DAD timer UAF)
cat >"$scratch/test_0003.c" <<'__TEST_0003__'
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <sys/socket.h>

#define FALSE 0
#define TRUE 1
#define NM_DHCP_CLIENT_EVENT_TYPE_BOUND 1
#define NM_DHCP_CLIENT_EVENT_TYPE_TERMINATED 2
#define IS_IPv4 (priv->config.addr_family == AF_INET)
#define _LOGD(fmt, ...) do { if (0) printf(fmt, ##__VA_ARGS__); } while (0)

typedef struct { int id; int active; } GSource;
typedef struct { unsigned len; void *pdata[2]; } GPtrArray;

typedef struct {
    void *l3cd_curr;
    void *l3cd_next;
    struct { int addr_family; } config;
    struct { int wait_ipv6_dad; int wait_dhcp_commit; } l3cfg_notify;
    struct { GSource *dad_timeout_source; } v6;
} NMDhcpClientPrivate;

typedef struct { NMDhcpClientPrivate priv; } NMDhcpClient;
#define NM_DHCP_CLIENT_GET_PRIVATE(s) (&(s)->priv)

static GSource source_pool[8];
static int next_source = 0;
static int active_sources = 0;
static int force_tentative = 0;
static GPtrArray fake_tentative = { .len = 0 };

static void nm_l3_config_data_reset(void **curr, void *next) { *curr = next; }
static int nm_l3_config_data_get_num_addresses(void *l3cd, int af) { (void) af; return l3cd ? 1 : 0; }
static void ipv6_dad_timeout(void) {}
static const char *nm_platform_ip6_address_to_string(void *a, char *buf, size_t n) {
    (void) a; (void) n; buf[0] = '\0'; return buf;
}
static void ipv6_tentative_addr_check(NMDhcpClient *s, GPtrArray **out, void *a, void *b) {
    (void) s; (void) a; (void) b;
    *out = force_tentative ? &fake_tentative : NULL;
}
static GSource *nm_g_timeout_add_seconds_source(int sec, void (*cb)(void), void *ud) {
    (void) sec; (void) cb; (void) ud;
    assert(next_source < 8);
    GSource *src = &source_pool[next_source++];
    src->id = next_source;
    src->active = 1;
    active_sources++;
    return src;
}
static void nm_clear_g_source_inst(GSource **srcp) {
    if (*srcp) {
        assert((*srcp)->active == 1);
        (*srcp)->active = 0;
        active_sources--;
        *srcp = NULL;
    }
}

#include "src/core/dhcp/nm-dhcp-client.c"

int main(void) {
    NMDhcpClient c = {0};
    c.priv.config.addr_family = AF_INET6;
    force_tentative = 1;

    /* Repeated tentative IPv6 leases must clear the previous DAD timer source. */
    l3_cfg_notify_cb(&c);
    assert(c.priv.l3cfg_notify.wait_ipv6_dad == TRUE);
    assert(c.priv.v6.dad_timeout_source != NULL);
    assert(active_sources == 1);
    GSource *first = c.priv.v6.dad_timeout_source;

    l3_cfg_notify_cb(&c);
    assert(first->active == 0);
    assert(c.priv.v6.dad_timeout_source != first);
    assert(active_sources == 1);

    /* Lease notify / stop on IPv6 clears any pending DAD timeout source. */
    _nm_dhcp_client_notify(&c, NM_DHCP_CLIENT_EVENT_TYPE_TERMINATED);
    assert(c.priv.l3cfg_notify.wait_ipv6_dad == FALSE);
    assert(c.priv.v6.dad_timeout_source == NULL);
    assert(active_sources == 0);

    /* IPv4 notify must not touch v6.dad_timeout_source. */
    c.priv.config.addr_family = AF_INET;
    GSource sentinel = { .id = 99, .active = 1 };
    c.priv.v6.dad_timeout_source = &sentinel;
    _nm_dhcp_client_notify(&c, NM_DHCP_CLIENT_EVENT_TYPE_BOUND);
    assert(c.priv.v6.dad_timeout_source == &sentinel);
    assert(sentinel.active == 1);

    puts("PASS: 0003 CVE-2026-135229 DHCPv6 DAD timer UAF");
    return 0;
}
__TEST_0003__

# 4. Behavioral harness for 0101 (WoWLAN wake retention)
cat >"$scratch/test_0101.c" <<'__TEST_0101__'
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

#define FALSE 0
#define TRUE 1
#define LOGD_SUSPEND 1
#define NM_DEVICE_STATE_UNMANAGED 10
#define NM_DEVICE_STATE_DISCONNECTED 30
#define NM_DEVICE_STATE_ACTIVATED 100
#define NM_UNMANAGED_MANAGER_DISABLED 1
#define NM_UNMAN_FLAG_OP_SET_UNMANAGED 1
#define NM_DEVICE_STATE_REASON_SLEEPING 37
#define _LOGD(dom, fmt, ...) do { (void)(dom); if (0) printf(fmt, ##__VA_ARGS__); } while (0)

typedef struct {
    const char *iface;
    int         is_software;
    int         wol;
    int         state;
    int         managed;
    int         dynamic_ip_updates;
    const char *last_update_reason;
    int         unmanaged_calls;
    int         state_changed_unmanaged;
} NMDevice;

typedef struct {
    void     *platform;
    NMDevice *devices[4];
    int       count;
} NMManagerPrivate;

typedef struct { NMManagerPrivate priv; } NMManager;
#define NM_MANAGER_GET_PRIVATE(s) (&(s)->priv)
#define c_list_for_each_entry(dev, head, field) \
    for (int _i = 0; _i < priv->count && ((dev) = priv->devices[_i], 1); _i++)

static int nm_device_is_software(NMDevice *d) { return d->is_software; }
static int device_is_wake_on_lan(void *p, NMDevice *d) { (void) p; return d->wol; }
static int nm_device_get_state(NMDevice *d) { return d->state; }
static const char *nm_device_get_ip_iface(NMDevice *d) { return d->iface; }
static int nm_device_get_managed(NMDevice *d, int flag) { (void) flag; return d->managed; }
static void nm_device_update_dynamic_ip_setup(NMDevice *d, const char *reason) {
    d->dynamic_ip_updates++;
    d->last_update_reason = reason;
}
static void nm_device_set_unmanaged_by_flags(NMDevice *d, int f, int op, int r) {
    (void) f; (void) op; (void) r;
    d->unmanaged_calls++;
    d->managed = 0;
}
static void nm_device_state_changed(NMDevice *d, int st, int r) {
    (void) r;
    d->state = st;
    if (st == NM_DEVICE_STATE_UNMANAGED)
        d->state_changed_unmanaged++;
}

#include "src/core/nm-manager.c"

int main(void) {
    NMDevice wowlan_active = { .iface = "wlan0", .wol = 1, .state = NM_DEVICE_STATE_ACTIVATED, .managed = 1 };
    NMDevice wowlan_dropped = { .iface = "wlan1", .wol = 1, .state = NM_DEVICE_STATE_DISCONNECTED, .managed = 1 };
    NMDevice non_wol = { .iface = "eth0", .wol = 0, .state = NM_DEVICE_STATE_ACTIVATED, .managed = 1 };
    NMDevice sw = { .iface = "lo", .is_software = 1, .wol = 1, .state = NM_DEVICE_STATE_ACTIVATED, .managed = 1 };

    NMManager m = { .priv = { .devices = { &wowlan_active, &wowlan_dropped, &non_wol, &sw }, .count = 4 } };
    wake_loop_excerpt(&m);

    /* Activated WoWLAN device stays activated and refreshes dynamic IP. */
    assert(wowlan_active.managed == 1);
    assert(wowlan_active.unmanaged_calls == 0);
    assert(wowlan_active.state == NM_DEVICE_STATE_ACTIVATED);
    assert(wowlan_active.dynamic_ip_updates == 1);
    assert(strcmp(wowlan_active.last_update_reason, "wake up") == 0);

    /* Dropped-link WoWLAN device still takes the existing teardown path. */
    assert(wowlan_dropped.unmanaged_calls == 1);
    assert(wowlan_dropped.state == NM_DEVICE_STATE_UNMANAGED);
    assert(wowlan_dropped.dynamic_ip_updates == 0);

    /* Non-WoWLAN and software devices are untouched by the WoWLAN keep branch. */
    assert(non_wol.unmanaged_calls == 0);
    assert(non_wol.dynamic_ip_updates == 0);
    assert(sw.unmanaged_calls == 0);
    assert(sw.dynamic_ip_updates == 0);

    puts("PASS: 0101 Aurora WoWLAN wake retention");
    return 0;
}
__TEST_0101__

# 5. Behavioral harness for 0102 + 0103 (iwd scan wait, lifecycle fix, known-network retry)
cat >"$scratch/test_0102_0103.c" <<'__TEST_0102_0103__'
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define FALSE 0
#define TRUE 1
#define G_SOURCE_REMOVE FALSE
#define G_DBUS_CALL_FLAGS_NONE 0
#define LOGD_DEVICE 1
#define LOGD_WIFI 2
#define NM_MAX(a, b) ((a) > (b) ? (a) : (b))
#define NM_SET_OUT(p, v) do { if (p) *(p) = (v); } while (0)
#define _LOGI(dom, fmt, ...) do { (void)(dom); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define _LOGW(dom, fmt, ...) do { (void)(dom); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define gs_free

typedef int gboolean;
typedef unsigned guint;
typedef int64_t gint64;
typedef uint64_t guint64;
typedef uint32_t guint32;
typedef void *gpointer;
typedef struct {} GObject;
typedef struct {} GAsyncResult;
typedef struct {} GDBusProxy;
typedef struct {} GCancellable;
typedef struct {} CList;
typedef struct {} NMIwdManager;
typedef struct {} NMManager;
typedef struct {} NMActRequestGetSecretsCallId;

typedef enum {
    NM_DEVICE_STATE_UNMANAGED = 10,
    NM_DEVICE_STATE_DISCONNECTED = 30,
    NM_DEVICE_STATE_PREPARE = 40,
    NM_DEVICE_STATE_CONFIG = 50,
    NM_DEVICE_STATE_FAILED = 120,
} NMDeviceState;

typedef enum {
    NM_DEVICE_STATE_REASON_NONE = 0,
    NM_DEVICE_STATE_REASON_NO_SECRETS = 7,
    NM_DEVICE_STATE_REASON_SUPPLICANT_FAILED = 10,
    NM_DEVICE_STATE_REASON_SSID_NOT_FOUND = 53,
} NMDeviceStateReason;

typedef enum {
    NM_ACT_STAGE_RETURN_SUCCESS = 1,
    NM_ACT_STAGE_RETURN_POSTPONE = 2,
    NM_ACT_STAGE_RETURN_FAILURE = 3,
} NMActStageReturn;

typedef enum {
    NM_ACTIVATION_REASON_USER_REQUEST = 1,
    NM_ACTIVATION_REASON_AUTOCONNECT = 2,
} NMActivationReason;

typedef struct { int hidden; } NMSettingWireless;
typedef struct { NMSettingWireless wireless; int known; } NMConnection;
typedef struct { NMConnection conn; int has_ts; guint64 ts; } NMSettingsConnection;
typedef struct {
    NMConnection         *applied;
    NMSettingsConnection *sett_conn;
    const char           *specific_obj;
    NMActivationReason    reason;
} NMActRequest;
typedef struct { const char *path; int fake; } NMWifiAP;

typedef struct {
    NMDeviceState        state;
    NMActRequest        *req;
    NMConnection        *applied_conn;
    NMWifiAP            *compatible_ap;
    NMDeviceStateReason  last_failed_reason;
    int                  stage1_scheduled;
    int                  scans_started;
} NMDevice;

typedef struct _NMDeviceIwd NMDeviceIwd;
#define NM_DEVICE(x) ((NMDevice *)(x))
#define NM_DEVICE_IWD(x) ((NMDeviceIwd *)(x))
#define NM_DEVICE_IWD_GET_PRIVATE(x) (&(x)->priv)
#define NM_ACTIVE_CONNECTION(x) (x)
#define NM_DBUS_OBJECT(x) (x)

static gint64 mock_now_msec = 1000;
static guint  next_timer_id = 1;
static guint  active_timer_id = 0;
static guint  last_timeout_ms = 0;
static gboolean (*active_timer_cb)(gpointer) = NULL;
static gpointer active_timer_ud = NULL;
static guint32 mock_retries = 4;
static const char *test_dbus_error = NULL;
static NMWifiAP dummy_ap = { .path = "/ap/1", .fake = 0 };
static GDBusProxy dummy_station;
static GCancellable dummy_cancellable;

static gint64 nm_utils_get_monotonic_timestamp_msec(void) { return mock_now_msec; }
static gboolean nm_streq0(const char *a, const char *b) {
    if (!a || !b) return a == b;
    return strcmp(a, b) == 0;
}
static void nm_clear_g_source(guint *id) {
    if (*id) {
        if (*id == active_timer_id) { active_timer_id = 0; active_timer_cb = NULL; }
        *id = 0;
    }
}
static void nm_clear_g_cancellable(GCancellable **c) { *c = NULL; }
static GCancellable *g_cancellable_new(void) { return &dummy_cancellable; }
static guint g_timeout_add(guint ms, gboolean (*cb)(gpointer), gpointer ud) {
    last_timeout_ms = ms;
    active_timer_id = next_timer_id++;
    active_timer_cb = cb;
    active_timer_ud = ud;
    return active_timer_id;
}
static void g_dbus_proxy_call(GDBusProxy *p, const char *m, void *a, int f, int t,
                              GCancellable *c, void (*cb)(GObject *, GAsyncResult *, gpointer),
                              gpointer ud) {
    (void) p; (void) a; (void) f; (void) t; (void) c; (void) cb;
    if (strcmp(m, "Scan") == 0)
        NM_DEVICE(ud)->scans_started++;
}
static NMDeviceState nm_device_get_state(NMDevice *d) { return d->state; }
static NMActRequest *nm_device_get_act_request(NMDevice *d) { return d->req; }
static NMConnection *nm_device_get_applied_connection(NMDevice *d) {
    return d->req ? d->req->applied : d->applied_conn;
}
static NMConnection *nm_act_request_get_applied_connection(NMActRequest *r) { return r->applied; }
static NMSettingsConnection *nm_act_request_get_settings_connection(NMActRequest *r) { return r->sett_conn; }
static NMActivationReason nm_active_connection_get_activation_reason(NMActRequest *r) { return r->reason; }
static const char *nm_active_connection_get_specific_object(NMActRequest *r) { return r->specific_obj; }
static void nm_active_connection_set_specific_object(NMActRequest *r, const char *p) { r->specific_obj = p; }
static NMSettingWireless *nm_connection_get_setting_wireless(NMConnection *c) { return &c->wireless; }
static gboolean nm_setting_wireless_get_hidden(NMSettingWireless *w) { return w->hidden; }
static NMConnection *nm_settings_connection_get_connection(NMSettingsConnection *sc) { return &sc->conn; }
static gboolean nm_settings_connection_get_timestamp(NMSettingsConnection *sc, guint64 *ts) {
    if (!sc->has_ts) return FALSE;
    if (ts) *ts = sc->ts;
    return TRUE;
}
static gboolean is_connection_known_network(NMIwdManager *m, NMConnection *c) { (void) m; return c->known; }
static NMManager *nm_device_get_manager(NMDevice *d) { (void) d; return NULL; }
static guint32 nm_manager_devcon_autoconnect_retries_get(NMManager *m, NMDevice *d, NMSettingsConnection *sc) {
    (void) m; (void) d; (void) sc;
    return mock_retries;
}
static const char *nm_dbus_object_get_path(NMWifiAP *ap) { return ap->path; }
static NMWifiAP *nm_wifi_ap_lookup_for_device(NMDevice *d, const char *p) {
    (void) p; return d->compatible_ap;
}
static NMWifiAP *mock_found_ap = NULL;
static NMWifiAP *nm_wifi_aps_find_first_compatible(CList *l, NMConnection *c) {
    (void) l; (void) c;
    return mock_found_ap;
}
static gboolean nm_wifi_ap_get_fake(NMWifiAP *ap) { return ap ? ap->fake : FALSE; }
static void set_current_ap(NMDeviceIwd *s, NMWifiAP *ap, gboolean f) { (void) s; (void) ap; (void) f; }
static void send_disconnect(NMDeviceIwd *s) { (void) s; }
static void assume_connection(NMDeviceIwd *s, NMWifiAP *ap) { (void) s; (void) ap; }
static void nm_device_recheck_auto_activate_schedule(NMDevice *d) { (void) d; }
static void nm_device_recheck_available_connections(NMDevice *d) { (void) d; }
static void nm_device_activate_schedule_stage1_device_prepare(NMDevice *d, gboolean sync) {
    (void) sync; d->stage1_scheduled++;
}
static void nm_device_state_changed(NMDevice *d, NMDeviceState st, NMDeviceStateReason r) {
    d->state = st;
    if (st == NM_DEVICE_STATE_FAILED) d->last_failed_reason = r;
}
static void *nm_utils_user_data_pack(void *a, void *b) { (void) b; return a; }
static void nm_act_request_get_secrets(void *a, int b, void *c, int d, void *e, void *f, void *g) {
    (void) a; (void) b; (void) c; (void) d; (void) e; (void) f; (void) g;
}
static NMWifiAP *ap_from_network(NMDeviceIwd *s) { (void) s; return &dummy_ap; }
static void ap_add_remove(NMDeviceIwd *s, gboolean add, NMWifiAP *ap, gboolean recheck) {
    (void) s; (void) add; (void) ap; (void) recheck;
}
static void g_object_unref(void *o) { (void) o; }
static void autoconnect_changed(void) {}
static void g_signal_handlers_disconnect_by_func(void *a, void (*b)(void), void *c) {
    (void) a; (void) b; (void) c;
}
static void nm_device_iwd_set_dbus_object(NMDeviceIwd *s, void *o) { (void) s; (void) o; }
static void scan_cb(GObject *s, GAsyncResult *r, gpointer u) { (void) s; (void) r; (void) u; }
static void schedule_periodic_scan(NMDeviceIwd *s, gboolean init) { (void) s; (void) init; }
static gboolean check_scanning_prohibited(NMDeviceIwd *s, gboolean p) { (void) s; (void) p; return FALSE; }

#include "src/core/devices/wifi/nm-device-iwd.c"

int main(void) {
    NMDeviceIwd dev;
    NMSettingsConnection sett_known = { .conn = { .wireless = { .hidden = 0 }, .known = 1 }, .has_ts = 1, .ts = 0 };
    NMSettingsConnection sett_unknown = { .conn = { .wireless = { .hidden = 0 }, .known = 0 }, .has_ts = 1, .ts = 0 };
    NMActRequest req = {
        .applied = &sett_known.conn,
        .sett_conn = &sett_known,
        .reason = NM_ACTIVATION_REASON_AUTOCONNECT,
    };
    NMDeviceStateReason fail_reason = NM_DEVICE_STATE_REASON_NONE;

    /* --- 0102: initial-scan wait, AP arrival, timeout, and lifecycle cleanup --- */
    memset(&dev, 0, sizeof(dev));
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.req = &req;
    dev.priv.dbus_station_proxy = &dummy_station;
    dev.priv.can_scan = 1;
    mock_now_msec = 10000;
    mock_found_ap = NULL;

    /* Not in iwd scan results yet -> postpone, trigger scan, arm 15s timer. */
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.parent.scans_started == 1);
    assert(dev.priv.ap_wait_id != 0);
    assert(dev.priv.ap_wait_deadline_msec == 25000);
    assert(last_timeout_ms == 15000);

    /* AP arrives before deadline -> ap_wait_check cancels timer and reschedules stage 1. */
    mock_now_msec = 12000;
    mock_found_ap = &dummy_ap;
    get_ordered_networks_cb(NULL, NULL, &dev);
    assert(dev.priv.ap_wait_id == 0);
    assert(dev.parent.stage1_scheduled == 1);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);
    assert(dev.priv.ap_wait_deadline_msec == 0);

    /* Timeout expiry -> fails with SSID_NOT_FOUND and clears deadline. */
    mock_found_ap = NULL;
    dev.priv.scan_requested = 0;
    dev.parent.stage1_scheduled = 0;
    mock_now_msec = 30000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.priv.ap_wait_deadline_msec == 45000);
    mock_now_msec = 45000;
    assert(active_timer_cb(active_timer_ud) == G_SOURCE_REMOVE);
    assert(dev.parent.stage1_scheduled == 1);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_FAILURE);
    assert(fail_reason == NM_DEVICE_STATE_REASON_SSID_NOT_FOUND);
    assert(dev.priv.ap_wait_deadline_msec == 0);

    /* Lifecycle regression: cancellation while iwd Station.State == "disconnected"
     * bypasses cleanup_association_attempt() in deactivate(); device_state_changed()
     * leaving PREPARE must cancel ap_wait_id and reset ap_wait_deadline_msec so a
     * later activation after >15s gets a fresh 15s wait instead of immediate failure.
     */
    mock_now_msec = 50000;
    dev.priv.scan_requested = 0;
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.priv.ap_wait_id != 0);
    assert(dev.priv.ap_wait_deadline_msec == 65000);

    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_NONE);
    assert(dev.priv.ap_wait_id == 0);
    assert(dev.priv.ap_wait_deadline_msec == 0);

    mock_now_msec = 80000;
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.priv.ap_wait_deadline_msec == 95000);

    /* Guard against non-PREPARE invocation of ap_wait_timeout_cb. */
    dev.parent.stage1_scheduled = 0;
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    assert(ap_wait_timeout_cb(&dev) == G_SOURCE_REMOVE);
    assert(dev.parent.stage1_scheduled == 0);
    assert(dev.priv.ap_wait_deadline_msec == 0);

    /* Network add event wakes postponed stage 1 via ap_wait_check; cleanup and dispose clear timer. */
    mock_now_msec = 100000;
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.stage1_scheduled = 0;
    mock_found_ap = NULL;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    mock_found_ap = &dummy_ap;
    nm_device_iwd_network_add_remove(&dev, NULL, true);
    assert(dev.priv.ap_wait_id == 0);
    assert(dev.parent.stage1_scheduled == 1);

    mock_found_ap = NULL;
    dev.priv.ap_wait_deadline_msec = 0;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    cleanup_association_attempt(&dev, FALSE);
    assert(dev.priv.ap_wait_id == 0 && dev.priv.ap_wait_deadline_msec == 0);

    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    dispose((GObject *)&dev);
    assert(dev.priv.ap_wait_id == 0 && dev.priv.ap_wait_deadline_msec == 0);

    /* Unknown hidden network takes add_new path immediately without postponing. */
    NMSettingsConnection sett_hidden = { .conn = { .wireless = { .hidden = 1 }, .known = 0 } };
    req.applied = &sett_hidden.conn;
    req.sett_conn = &sett_hidden;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);
    assert(dev.priv.ap_wait_id == 0 && dev.priv.ap_wait_deadline_msec == 0);

    (void) initial_check_assume;
    (void) wifi_secrets_get_one;
    (void) schedule_periodic_scan;
    (void) check_scanning_prohibited;

    /* --- 0103: zero-timestamp known network + transient connect retry --- */
    assert(can_auto_connect(NM_DEVICE(&dev), &sett_known, NULL) == TRUE);
    assert(can_auto_connect(NM_DEVICE(&dev), &sett_unknown, NULL) == FALSE);

    /* AUTOCONNECT + known + !iwd_autoconnect + !secrets_requested + retries > 1 -> retry */
    dev.priv.iwd_autoconnect = 0;
    dev.priv.secrets_requested = 0;
    dev.parent.req = &req;
    req.applied = &sett_known.conn;
    req.sett_conn = &sett_known;
    req.reason = NM_ACTIVATION_REASON_AUTOCONNECT;
    mock_retries = 4;
    test_dbus_error = "net.connman.iwd.Failed";
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_SUPPLICANT_FAILED);

    /* Last retry (retries == 1) -> NO_SECRETS */
    mock_retries = 1;
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_NO_SECRETS);

    /* IWD requested secrets during connect -> NO_SECRETS even with retries > 1 */
    mock_retries = 4;
    nm_device_iwd_agent_query(&dev);
    assert(dev.priv.secrets_requested == 1);
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_NO_SECRETS);

    /* act_stage2_config resets secrets_requested for a fresh connect attempt */
    act_stage2_config(NM_DEVICE(&dev));
    assert(dev.priv.secrets_requested == 0);

    /* User-initiated activation -> NO_SECRETS */
    req.reason = NM_ACTIVATION_REASON_USER_REQUEST;
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_NO_SECRETS);

    /* Unknown network -> NO_SECRETS */
    req.reason = NM_ACTIVATION_REASON_AUTOCONNECT;
    req.applied = &sett_unknown.conn;
    req.sett_conn = &sett_unknown;
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_NO_SECRETS);

    /* NULL req or NULL sett_conn -> safe FALSE -> NO_SECRETS */
    req.applied = &sett_known.conn;
    req.sett_conn = NULL;
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_NO_SECRETS);
    dev.parent.req = NULL;
    dev.parent.applied_conn = &sett_known.conn;
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_NO_SECRETS);

    puts("PASS: 0102/0103 Aurora iwd scan-wait, lifecycle cleanup, and known-network retry");
    return 0;
}
__TEST_0102_0103__

for t in test_0002 test_0003 test_0101 test_0102_0103; do
  gcc -O2 -Wall -Wextra -Werror -I"$scratch" "$scratch/${t}.c" -o "$scratch/${t}"
  out=$("$scratch/${t}")
  printf '%s\n' "$out"
  grep -Fq 'PASS:' <<<"$out"
done
