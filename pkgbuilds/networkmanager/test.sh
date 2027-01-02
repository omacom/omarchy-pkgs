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
  "$scratch/src/core/ndisc" \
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

cat >"$scratch/src/core/ndisc/nm-ndisc.h" <<'__NM_NDISC_H__'
gboolean nm_ndisc_set_iid(NMNDisc *ndisc, const NMUtilsIPv6IfaceId iid, gboolean is_token);
void     nm_ndisc_start(NMNDisc *ndisc);
void     nm_ndisc_stop(NMNDisc *ndisc);
void     nm_ndisc_set_config(NMNDisc *ndisc, const NML3ConfigData *l3cd);
NMNDiscConfigMap
nm_ndisc_dad_failed(NMNDisc *ndisc, GArray *addresses, gboolean emit_changed_signal);
__NM_NDISC_H__

cat >"$scratch/src/core/ndisc/nm-ndisc.c" <<'__NM_NDISC_C__'
void
nm_ndisc_start(NMNDisc *ndisc)
{
    announce_router_initial(ndisc);
}

void
nm_ndisc_stop(NMNDisc *ndisc)
{
    (void) ndisc;
}
__NM_NDISC_C__

cat >"$scratch/src/core/devices/nm-device.c" <<'__NM_DEVICE_C__'
void
nm_device_update_dynamic_ip_setup(NMDevice *self, const char *reason)
{
    NMDevicePrivate *priv = NM_DEVICE_GET_PRIVATE(self);
    (void) reason;

    if (priv->ipdhcp_data_4.state != NM_DEVICE_IP_STATE_NONE)
        _dev_ipdhcpx_restart(self, AF_INET, FALSE);
    if (priv->ipdhcp_data_6.state != NM_DEVICE_IP_STATE_NONE)
        _dev_ipdhcpx_restart(self, AF_INET6, FALSE);

    if (priv->ipac6_data.ndisc) {
        /* FIXME: todo */
    }
    if (priv->ipshared_data_4.v4.dnsmasq_manager) {
        /* FIXME: todo */
    }
}
__NM_DEVICE_C__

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

cat >"$scratch/src/core/devices/wifi/nm-iwd-manager.h" <<'__NM_IWD_MANAGER_H__'
gboolean nm_iwd_manager_is_known_network(NMIwdManager        *self,
                                         const char          *name,
                                         NMIwdNetworkSecurity security);

NMSettingsConnection *nm_iwd_manager_get_ap_mirror_connection(NMIwdManager *self, NMWifiAP *ap);

GDBusProxy *
nm_iwd_manager_get_dbus_interface(NMIwdManager *self);
__NM_IWD_MANAGER_H__

cat >"$scratch/src/core/devices/wifi/nm-iwd-manager.c" <<'__NM_IWD_MANAGER_C__'
gboolean
nm_iwd_manager_is_known_network(NMIwdManager *self, const char *name, NMIwdNetworkSecurity security)
{
    NMIwdManagerPrivate *priv  = NM_IWD_MANAGER_GET_PRIVATE(self);
    KnownNetworkId       kn_id = {name, security};

    return g_hash_table_contains(priv->known_networks, &kn_id);
}

NMSettingsConnection *
nm_iwd_manager_get_ap_mirror_connection(NMIwdManager *self, NMWifiAP *ap)
{
    (void) self;
    (void) ap;
    return NULL;
}
__NM_IWD_MANAGER_C__

cat >"$scratch/src/core/devices/wifi/nm-device-iwd.c" <<'__NM_DEVICE_IWD__'
typedef struct {
    NMIwdManager                 *manager;
    void                         *dbus_obj;
    GDBusProxy                   *dbus_station_proxy;
    CList                         aps_lst_head;
    NMWifiAP                     *current_ap;
    NMActiveConnection           *assumed_ac;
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
update_aps(NMDeviceIwd *self)
{
    (void) self;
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

static void
deactivate(NMDevice *device)
{
    NMDeviceIwd        *self = NM_DEVICE_IWD(device);
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);

    /* Don't cause IWD to break the connection being assumed */
    if (priv->assuming)
        return;

    if (priv->dbus_station_proxy) {
        gs_unref_variant GVariant *value =
            g_dbus_proxy_get_cached_property(priv->dbus_station_proxy, "State");
        if (NM_IN_STRSET(get_variant_state(value), "connected", "connecting", "roaming"))
            send_disconnect(self);
    }
}

static void
deactivate_async(NMDevice *device, GCancellable *cancellable, gpointer user_data)
{
    NMDeviceIwd        *self = NM_DEVICE_IWD(device);
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);

    if (!priv->dbus_obj) {
        nm_utils_invoke_on_idle(cancellable, disconnect_cb_on_idle, user_data);
        return;
    }

    cleanup_association_attempt(self, FALSE);
    priv->act_mode_switch = FALSE;

    if (priv->iwd_autoconnect && nm_device_get_state(device) < NM_DEVICE_STATE_DISCONNECTED) {
        nm_utils_invoke_on_idle(cancellable, disconnect_cb_on_idle, user_data);
        return;
    }

    if (priv->dbus_station_proxy) {
        g_dbus_proxy_call(priv->dbus_station_proxy,
                          "Disconnect",
                          NULL,
                          G_DBUS_CALL_FLAGS_NONE,
                          -1,
                          cancellable,
                          NULL,
                          user_data);
    }
}

static gboolean
is_connection_known_network(NMIwdManager *manager, NMConnection *connection)
{
    NMIwdNetworkSecurity security;
    gs_free char        *ssid = NULL;

    if (!nm_wifi_connection_get_iwd_ssid_and_security(connection, &ssid, &security))
        return FALSE;

    return nm_iwd_manager_is_known_network(manager, ssid, security);
}

static gboolean
is_ap_known_network(NMIwdManager *manager, NMWifiAP *ap)
{
    (void) manager;
    (void) ap;
    return FALSE;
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

static CList *
_nm_device_iwd_get_aps(NMDeviceIwd *self)
{
    return &NM_DEVICE_IWD_GET_PRIVATE(self)->aps_lst_head;
}

static void
scan_cb(GObject *source, GAsyncResult *res, gpointer user_data)
{
    NMDeviceIwd        *self  = user_data;
    NMDeviceIwdPrivate *priv  = NM_DEVICE_IWD_GET_PRIVATE(self);
    int                 error = mock_scan_error;
    (void) source;
    (void) res;

    priv->scan_requested = FALSE;

    /* If we got an error, there is no scan in progress and no retry
     * scheduled when priv->scanning goes back to false.  On error,
     * schedule a retry now.
     */
    if (error && !priv->scanning)
        schedule_periodic_scan(self, FALSE);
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
    _LOGD(LOGD_DEVICE | LOGD_WIFI, "assuming connection in initial_check_assume");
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
set_can_scan(NMDeviceIwd *self, gboolean can_scan)
{
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);

    priv->can_scan = !!can_scan;

    if (!priv->iwd_autoconnect)
        schedule_periodic_scan(self, TRUE);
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
    case NM_DEVICE_STATE_UNAVAILABLE:
        /*
         * If the device is enabled and the IWD manager is ready,
         * transition to DISCONNECTED because the device is now
         * ready to use.
         */
        if (priv->enabled && priv->dbus_station_proxy) {
            nm_device_queue_recheck_available(device,
                                              NM_DEVICE_STATE_REASON_SUPPLICANT_AVAILABLE,
                                              NM_DEVICE_STATE_REASON_SUPPLICANT_FAILED);
        }
        break;
    case NM_DEVICE_STATE_DISCONNECTED:
        if (old_state == NM_DEVICE_STATE_UNAVAILABLE)
            initial_check_assume(self);
        break;
    case NM_DEVICE_STATE_IP_CONFIG:
        s_wireless =
            NULL;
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

static void
state_changed(NMDeviceIwd *self, const char *new_state)
{
    NMDeviceIwdPrivate *priv          = NM_DEVICE_IWD_GET_PRIVATE(self);
    NMDevice           *device        = NM_DEVICE(self);
    NMDeviceState       dev_state     = nm_device_get_state(device);
    gboolean            nm_connection = priv->current_ap != NULL;
    NMWifiAP           *ap            = &dummy_ap;

    if (priv->iwd_autoconnect) {
        /* If IWD was in the disconnected state and transitioned to
         * "connecting" but we were already in NEED_AUTH because we handled an
         * agent query -- IWD normally stays in "disconnected" until it has all
         * the secrets -- we record this fact and remain in NEED_AUTH.
         */
        if (!nm_connection) {
            _LOGD(LOGD_DEVICE | LOGD_WIFI, "This is a new connection, 'assuming' it");
            assume_connection(self, ap);
            return;
        }
    }

    if (0) {
        return;
    }

    /* Don't allow new connection until iwd exits disconnecting and no
     * Connect callback is pending.
     */
    if (!priv->iwd_autoconnect && NM_IN_STRSET(new_state, "disconnected")) {
        priv->nm_autoconnect = TRUE;
    }
}

static void
scanning_changed(NMDeviceIwd *self, gboolean new_scanning)
{
    NMDeviceIwdPrivate *priv = NM_DEVICE_IWD_GET_PRIVATE(self);

    priv->scanning = !!new_scanning;

    if (!priv->scanning) {
        update_aps(self);

        if (!priv->scan_requested && !priv->iwd_autoconnect)
            schedule_periodic_scan(self, FALSE);
    }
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

# 4. Behavioral harness for 0101 (WoWLAN wake retention, SLAAC solicit, connectivity check, unmanaged guard)
cat >"$scratch/test_0101.c" <<'__TEST_0101__'
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>

#define FALSE 0
#define TRUE 1
#define LOGD_SUSPEND 1
#define NM_DEVICE_STATE_UNMANAGED 10
#define NM_DEVICE_STATE_DISCONNECTED 30
#define NM_DEVICE_STATE_ACTIVATED 100
#define NM_DEVICE_IP_STATE_NONE 0
#define NM_DEVICE_IP_STATE_DONE 1
#define NM_UNMANAGED_MANAGER_DISABLED 1
#define NM_UNMAN_FLAG_OP_SET_UNMANAGED 1
#define NM_DEVICE_STATE_REASON_SLEEPING 37
#define NM_NDISC_NODE_TYPE_HOST 1
#define NM_NDISC_NODE_TYPE_ROUTER 2
#define _LOGD(dom, fmt, ...) do { (void)(dom); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define g_return_if_fail(cond) do { if (!(cond)) return; } while (0)

typedef int gboolean;
typedef int NMUtilsIPv6IfaceId;
typedef int NMNDiscConfigMap;
typedef struct {} NML3ConfigData;
typedef struct {} GArray;

typedef struct {
    struct { int node_type; } config;
    int solicit_calls;
} NMNDiscPrivate;

typedef struct {
    int            valid;
    NMNDiscPrivate priv;
} NMNDisc;

#define NM_IS_NDISC(n) ((n) != NULL && (n)->valid)
#define NM_NDISC_GET_PRIVATE(n) (&(n)->priv)

static void announce_router_initial(NMNDisc *n) { (void) n; }
static void solicit_timer_start(NMNDisc *n) { n->priv.solicit_calls++; }

#include "src/core/ndisc/nm-ndisc.h"
#include "src/core/ndisc/nm-ndisc.c"

typedef struct {
    struct { int state; } ipdhcp_data_4;
    struct { int state; } ipdhcp_data_6;
    struct { NMNDisc *ndisc; } ipac6_data;
    struct { struct { void *dnsmasq_manager; } v4; } ipshared_data_4;
} NMDevicePrivate;

typedef struct {
    const char      *iface;
    int              is_software;
    int              wol;
    int              state;
    int              managed;
    int              dhcp4_restarts;
    int              dhcp6_restarts;
    int              connectivity_checks;
    int              unmanaged_calls;
    int              state_changed_unmanaged;
    NMDevicePrivate  priv;
} NMDevice;

#define NM_DEVICE_GET_PRIVATE(d) (&(d)->priv)

static void _dev_ipdhcpx_restart(NMDevice *d, int af, gboolean force) {
    (void) force;
    if (af == AF_INET) d->dhcp4_restarts++;
    if (af == AF_INET6) d->dhcp6_restarts++;
}

#include "src/core/devices/nm-device.c"

typedef struct {
    void     *platform;
    NMDevice *devices[5];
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
static void nm_device_check_connectivity_update_interval(NMDevice *d) { d->connectivity_checks++; }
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
    NMNDisc host_ndisc = { .valid = 1, .priv = { .config = { .node_type = NM_NDISC_NODE_TYPE_HOST } } };
    NMNDisc router_ndisc = { .valid = 1, .priv = { .config = { .node_type = NM_NDISC_NODE_TYPE_ROUTER } } };

    NMDevice wowlan_active = {
        .iface = "wlan0", .wol = 1, .state = NM_DEVICE_STATE_ACTIVATED, .managed = 1,
        .priv = {
            .ipdhcp_data_4 = { .state = NM_DEVICE_IP_STATE_DONE },
            .ipdhcp_data_6 = { .state = NM_DEVICE_IP_STATE_DONE },
            .ipac6_data = { .ndisc = &host_ndisc },
        },
    };
    NMDevice wowlan_unmanaged = { .iface = "wlan2", .wol = 1, .state = NM_DEVICE_STATE_ACTIVATED, .managed = 0 };
    NMDevice wowlan_dropped = { .iface = "wlan1", .wol = 1, .state = NM_DEVICE_STATE_DISCONNECTED, .managed = 1 };
    NMDevice non_wol = { .iface = "eth0", .wol = 0, .state = NM_DEVICE_STATE_ACTIVATED, .managed = 1 };
    NMDevice sw = { .iface = "lo", .is_software = 1, .wol = 1, .state = NM_DEVICE_STATE_ACTIVATED, .managed = 1 };

    NMManager m = {
        .priv = {
            .devices = { &wowlan_active, &wowlan_unmanaged, &wowlan_dropped, &non_wol, &sw },
            .count = 5,
        },
    };
    wake_loop_excerpt(&m);

    /* Activated + managed WoWLAN device stays activated, restarts DHCPv4/v6,
     * sends IPv6 router solicitation, and re-runs connectivity check. */
    assert(wowlan_active.managed == 1);
    assert(wowlan_active.unmanaged_calls == 0);
    assert(wowlan_active.state == NM_DEVICE_STATE_ACTIVATED);
    assert(wowlan_active.dhcp4_restarts == 1);
    assert(wowlan_active.dhcp6_restarts == 1);
    assert(host_ndisc.priv.solicit_calls == 1);
    assert(wowlan_active.connectivity_checks == 1);

    /* Router-mode NMNDisc ignores nm_ndisc_solicit(). */
    nm_ndisc_solicit(&router_ndisc);
    assert(router_ndisc.priv.solicit_calls == 0);

    /* Activated but unmanaged WoWLAN device is NOT kept; transitions to UNMANAGED. */
    assert(wowlan_unmanaged.unmanaged_calls == 1);
    assert(wowlan_unmanaged.state == NM_DEVICE_STATE_UNMANAGED);
    assert(wowlan_unmanaged.connectivity_checks == 0);

    /* Dropped-link WoWLAN device still takes the existing teardown path. */
    assert(wowlan_dropped.unmanaged_calls == 1);
    assert(wowlan_dropped.state == NM_DEVICE_STATE_UNMANAGED);
    assert(wowlan_dropped.connectivity_checks == 0);

    /* Non-WoWLAN and software devices are untouched by the WoWLAN keep branch. */
    assert(non_wol.unmanaged_calls == 0);
    assert(non_wol.connectivity_checks == 0);
    assert(sw.unmanaged_calls == 0);
    assert(sw.connectivity_checks == 0);

    puts("PASS: 0101 Aurora WoWLAN wake retention, SLAAC solicit, and connectivity refresh");
    return 0;
}
__TEST_0101__

# 5. Behavioral harness for 0102 + 0103 (iwd scan wait/retry, unsolicited-connect guard, known-network retry)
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
#define G_MAXUINT32 UINT32_MAX
#define NM_AUTOCONNECT_RETRIES_FOREVER G_MAXUINT32
#define LOGD_DEVICE 1
#define LOGD_WIFI 2
#define NM_MAX(a, b) ((a) > (b) ? (a) : (b))
#define NM_SET_OUT(p, v) do { if (p) *(p) = (v); } while (0)
#define NM_DEVICE_AUTOCONNECT_BLOCKED_ALL 1
#define _LOGD(dom, fmt, ...) do { (void)(dom); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define _LOGI(dom, fmt, ...) do { (void)(dom); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define _LOGW(dom, fmt, ...) do { (void)(dom); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define gs_free
#define gs_unref_variant
#define G_VARIANT_TYPE_STRING 1
#define G_VARIANT_TYPE_OBJECT_PATH 2

static bool nm_in_strset_impl(const char *s, const char *const *list) {
    if (!s) return false;
    for (; *list; list++) {
        if (strcmp(s, *list) == 0) return true;
    }
    return false;
}
#define NM_IN_STRSET(s, ...) nm_in_strset_impl((s), (const char *const[]){ __VA_ARGS__, NULL })
#define nm_streq(a, b) (strcmp((a), (b)) == 0)

typedef int gboolean;
typedef unsigned guint;
typedef int64_t gint64;
typedef uint64_t guint64;
typedef uint32_t guint32;
typedef void *gpointer;
typedef struct {} GObject;
typedef struct {} GAsyncResult;
typedef struct {} GCancellable;
typedef struct {} CList;
typedef struct {} NMManager;
typedef struct {} NMActiveConnection;
typedef struct {} NMActRequestGetSecretsCallId;

typedef enum {
    NM_IWD_NETWORK_SECURITY_OPEN = 0,
    NM_IWD_NETWORK_SECURITY_PSK = 1,
} NMIwdNetworkSecurity;

typedef struct {
    int         type;
    const char *str;
} GVariant;

typedef struct {
    GVariant *last_connected;
    GVariant *station_state;
    GVariant *connected_network;
} GDBusProxy;

typedef struct {
    const char          *name;
    NMIwdNetworkSecurity security;
} KnownNetworkId;

typedef struct {
    GDBusProxy *known_network;
} KnownNetworkData;

typedef struct {
    const char      *name;
    KnownNetworkData data;
    int              present;
} MockKnownEntry;

typedef struct {
    MockKnownEntry entries[4];
    int            count;
} GHashTable;

typedef struct {
    GHashTable *known_networks;
} NMIwdManagerPrivate;

typedef struct {
    NMIwdManagerPrivate priv;
} NMIwdManager;

#define NM_IWD_MANAGER_GET_PRIVATE(m) (&(m)->priv)

static KnownNetworkData *g_hash_table_lookup(GHashTable *ht, const KnownNetworkId *id) {
    for (int i = 0; i < ht->count; i++) {
        if (ht->entries[i].present && strcmp(ht->entries[i].name, id->name) == 0)
            return &ht->entries[i].data;
    }
    return NULL;
}
static gboolean g_hash_table_contains(GHashTable *ht, const KnownNetworkId *id) {
    return g_hash_table_lookup(ht, id) != NULL;
}
static GVariant *g_dbus_proxy_get_cached_property(GDBusProxy *p, const char *prop) {
    if (!p) return NULL;
    if (strcmp(prop, "LastConnectedTime") == 0)
        return p->last_connected;
    if (strcmp(prop, "State") == 0)
        return p->station_state;
    if (strcmp(prop, "ConnectedNetwork") == 0)
        return p->connected_network;
    return NULL;
}
static const char *get_variant_state(const GVariant *v) {
    return (v && v->type == G_VARIANT_TYPE_STRING) ? v->str : NULL;
}
static gboolean g_variant_is_of_type(const GVariant *v, int t) { return v && v->type == t; }
static const char *g_variant_get_string(const GVariant *v, size_t *len) {
    if (len) *len = strlen(v->str);
    return v->str;
}

typedef enum {
    NM_DEVICE_STATE_UNMANAGED = 10,
    NM_DEVICE_STATE_UNAVAILABLE = 20,
    NM_DEVICE_STATE_DISCONNECTED = 30,
    NM_DEVICE_STATE_PREPARE = 40,
    NM_DEVICE_STATE_CONFIG = 50,
    NM_DEVICE_STATE_IP_CONFIG = 70,
    NM_DEVICE_STATE_DEACTIVATING = 110,
    NM_DEVICE_STATE_FAILED = 120,
} NMDeviceState;

typedef enum {
    NM_DEVICE_STATE_REASON_NONE = 0,
    NM_DEVICE_STATE_REASON_NO_SECRETS = 7,
    NM_DEVICE_STATE_REASON_SUPPLICANT_FAILED = 10,
    NM_DEVICE_STATE_REASON_SUPPLICANT_TIMEOUT = 11,
    NM_DEVICE_STATE_REASON_SUPPLICANT_AVAILABLE = 42,
    NM_DEVICE_STATE_REASON_SSID_NOT_FOUND = 53,
    NM_DEVICE_STATE_REASON_USER_REQUESTED = 39,
    NM_DEVICE_STATE_REASON_NEW_ACTIVATION = 60,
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
typedef struct {
    NMSettingWireless    wireless;
    const char          *ssid;
    NMIwdNetworkSecurity security;
} NMConnection;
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
    int                  disconnects_sent;
    int                  assumed_calls;
    int                  autoconnect_blocked;
} NMDevice;

typedef struct _NMDeviceIwd NMDeviceIwd;
#define NM_DEVICE(x) ((NMDevice *)(x))
#define NM_DEVICE_IWD(x) ((NMDeviceIwd *)(x))
#define NM_DEVICE_IWD_GET_PRIVATE(x) (&(x)->priv)
#define NM_ACTIVE_CONNECTION(x) (x)
#define NM_DBUS_OBJECT(x) (x)

#include "src/core/devices/wifi/nm-iwd-manager.h"
#include "src/core/devices/wifi/nm-iwd-manager.c"

static gint64 mock_now_msec = 1000;
static guint  next_timer_id = 1;
static guint  wait_timer_id = 0;
static guint  scan_retry_timer_id = 0;
static guint  assume_idle_id = 0;
static guint  last_timeout_ms = 0;
static guint  last_retry_sec = 0;
static gboolean (*wait_timer_cb)(gpointer) = NULL;
static gpointer wait_timer_ud = NULL;
static gboolean (*scan_retry_cb)(gpointer) = NULL;
static gpointer scan_retry_ud = NULL;
static gboolean (*assume_idle_cb)(gpointer) = NULL;
static gpointer assume_idle_ud = NULL;
static guint32 mock_retries = 4;
static int mock_scan_error = 0;
static const char *test_dbus_error = NULL;
static NMWifiAP dummy_ap = { .path = "/ap/1", .fake = 0 };
static GDBusProxy dummy_station;
static GCancellable dummy_cancellable;

static gint64 nm_utils_get_monotonic_timestamp_msec(void) { return mock_now_msec; }
static gboolean nm_streq0(const char *a, const char *b) {
    if (!a || !b) return a == b;
    return strcmp(a, b) == 0;
}
static const char *nm_ref_string_get_str(const char *s) { return s; }
static const char *nm_wifi_ap_get_supplicant_path(NMWifiAP *ap) { return ap ? ap->path : NULL; }
static void nm_clear_g_source(guint *id) {
    if (*id) {
        if (*id == wait_timer_id) { wait_timer_id = 0; wait_timer_cb = NULL; }
        if (*id == scan_retry_timer_id) { scan_retry_timer_id = 0; scan_retry_cb = NULL; }
        if (*id == assume_idle_id) { assume_idle_id = 0; assume_idle_cb = NULL; }
        *id = 0;
    }
}
static void nm_clear_g_cancellable(GCancellable **c) { *c = NULL; }
static GCancellable *g_cancellable_new(void) { return &dummy_cancellable; }
static guint g_idle_add(gboolean (*cb)(gpointer), gpointer ud) {
    assume_idle_id = next_timer_id++;
    assume_idle_cb = cb;
    assume_idle_ud = ud;
    return assume_idle_id;
}
static void nm_device_queue_recheck_available(NMDevice *d, NMDeviceStateReason a, NMDeviceStateReason b) {
    (void) d; (void) a; (void) b;
}
static guint g_timeout_add(guint ms, gboolean (*cb)(gpointer), gpointer ud) {
    last_timeout_ms = ms;
    wait_timer_id = next_timer_id++;
    wait_timer_cb = cb;
    wait_timer_ud = ud;
    return wait_timer_id;
}
static guint g_timeout_add_seconds(guint sec, gboolean (*cb)(gpointer), gpointer ud) {
    last_retry_sec = sec;
    scan_retry_timer_id = next_timer_id++;
    scan_retry_cb = cb;
    scan_retry_ud = ud;
    return scan_retry_timer_id;
}
static void g_dbus_proxy_call(GDBusProxy *p, const char *m, void *a, int f, int t,
                              GCancellable *c, void (*cb)(GObject *, GAsyncResult *, gpointer),
                              gpointer ud) {
    (void) p; (void) a; (void) f; (void) t; (void) c; (void) cb;
    if (strcmp(m, "Scan") == 0)
        NM_DEVICE(ud)->scans_started++;
    else if (strcmp(m, "Disconnect") == 0)
        NM_DEVICE(ud)->disconnects_sent++;
}
static int mock_idle_callbacks = 0;
static void disconnect_cb_on_idle(void) {}
static void nm_utils_invoke_on_idle(GCancellable *c, void (*cb)(void), gpointer ud) {
    (void) c; (void) cb; (void) ud;
    mock_idle_callbacks++;
}
static gboolean nm_wifi_connection_get_iwd_ssid_and_security(NMConnection *c,
                                                             char **ssid,
                                                             NMIwdNetworkSecurity *sec) {
    if (!c || !c->ssid) return FALSE;
    *ssid = (char *) c->ssid;
    *sec = c->security;
    return TRUE;
}
static NMDeviceState nm_device_get_state(NMDevice *d) { return d->state; }
static int nm_device_autoconnect_blocked_get(NMDevice *d, int mask) {
    (void) mask;
    return d->autoconnect_blocked;
}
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
static void send_disconnect(NMDeviceIwd *s) { NM_DEVICE(s)->disconnects_sent++; }
static void assume_connection(NMDeviceIwd *s, NMWifiAP *ap) { (void) ap; NM_DEVICE(s)->assumed_calls++; }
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
static void schedule_periodic_scan(NMDeviceIwd *s, gboolean init) { (void) s; (void) init; }
static gboolean check_scanning_prohibited(NMDeviceIwd *s, gboolean p) { (void) s; (void) p; return FALSE; }

#include "src/core/devices/wifi/nm-device-iwd.c"

int main(void) {
    GVariant v_connected = { .type = G_VARIANT_TYPE_STRING, .str = "2027-01-02T00:00:00Z" };
    GVariant v_empty = { .type = G_VARIANT_TYPE_STRING, .str = "" };
    GDBusProxy proxy_connected = { .last_connected = &v_connected };
    GDBusProxy proxy_untested_empty = { .last_connected = &v_empty };
    GDBusProxy proxy_untested_none = { .last_connected = NULL };

    GHashTable known_ht = {
        .entries = {
            { .name = "known-connected", .data = { .known_network = &proxy_connected }, .present = 1 },
            { .name = "known-empty", .data = { .known_network = &proxy_untested_empty }, .present = 1 },
            { .name = "known-none", .data = { .known_network = &proxy_untested_none }, .present = 1 },
        },
        .count = 3,
    };
    NMIwdManager mgr = { .priv = { .known_networks = &known_ht } };

    NMSettingsConnection sett_known = {
        .conn = { .wireless = { .hidden = 0 }, .ssid = "known-connected", .security = NM_IWD_NETWORK_SECURITY_PSK },
        .has_ts = 1, .ts = 0,
    };
    NMSettingsConnection sett_untested_empty = {
        .conn = { .wireless = { .hidden = 0 }, .ssid = "known-empty", .security = NM_IWD_NETWORK_SECURITY_PSK },
        .has_ts = 1, .ts = 0,
    };
    NMSettingsConnection sett_untested_none = {
        .conn = { .wireless = { .hidden = 0 }, .ssid = "known-none", .security = NM_IWD_NETWORK_SECURITY_PSK },
        .has_ts = 1, .ts = 0,
    };
    NMSettingsConnection sett_unknown = {
        .conn = { .wireless = { .hidden = 0 }, .ssid = "unknown-net", .security = NM_IWD_NETWORK_SECURITY_PSK },
        .has_ts = 1, .ts = 0,
    };
    NMActRequest req = {
        .applied = &sett_known.conn,
        .sett_conn = &sett_known,
        .reason = NM_ACTIVATION_REASON_AUTOCONNECT,
    };
    NMDeviceStateReason fail_reason = NM_DEVICE_STATE_REASON_NONE;
    NMDeviceIwd dev;

    /* --- 0102: initial-scan wait, AP arrival, timeout, scan retry, and lifecycle --- */
    memset(&dev, 0, sizeof(dev));
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.req = &req;
    dev.priv.manager = &mgr;
    dev.priv.dbus_obj = (void *) 0x1;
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

    /* Transient Scan() error while waiting (even with iwd_autoconnect=1) -> schedules 1s retry. */
    dev.priv.iwd_autoconnect = 1;
    mock_scan_error = 1;
    scan_cb(NULL, NULL, &dev);
    assert(dev.priv.scan_requested == 0);
    assert(dev.priv.ap_wait_scan_id != 0);
    assert(last_retry_sec == 1);
    assert(scan_retry_cb(scan_retry_ud) == G_SOURCE_REMOVE);
    assert(dev.parent.scans_started == 2);

    /* Busy scan completes without AP (even with iwd_autoconnect=1) -> schedules 1s retry. */
    dev.priv.scan_requested = 0;
    dev.priv.scanning = 1;
    scanning_changed(&dev, FALSE);
    assert(dev.priv.ap_wait_scan_id != 0);
    assert(scan_retry_cb(scan_retry_ud) == G_SOURCE_REMOVE);
    assert(dev.parent.scans_started == 3);

    /* Station finishes disconnecting (can_scan FALSE -> TRUE) -> schedules 1s retry. */
    dev.priv.scan_requested = 0;
    set_can_scan(&dev, FALSE);
    assert(dev.priv.ap_wait_scan_id == 0);
    set_can_scan(&dev, TRUE);
    assert(dev.priv.ap_wait_scan_id != 0);

    /* Unsolicited iwd autoconnect while waiting -> defers assume WITHOUT calling
     * Station.Disconnect() (which would disable iwd station-wide autoconnect). */
    GVariant v_st_connecting = { .type = G_VARIANT_TYPE_STRING, .str = "connecting" };
    GVariant v_st_disconnecting = { .type = G_VARIANT_TYPE_STRING, .str = "disconnecting" };
    GVariant v_st_connected = { .type = G_VARIANT_TYPE_STRING, .str = "connected" };
    GVariant v_st_disconnected = { .type = G_VARIANT_TYPE_STRING, .str = "disconnected" };
    GVariant v_cn_target = { .type = G_VARIANT_TYPE_OBJECT_PATH, .str = "/ap/1" };
    GVariant v_cn_other = { .type = G_VARIANT_TYPE_OBJECT_PATH, .str = "/ap/other" };

    dummy_station.station_state = &v_st_connecting;
    dummy_station.connected_network = &v_cn_target;
    state_changed(&dev, "connecting");
    assert(dev.parent.disconnects_sent == 0);
    assert(dev.parent.assumed_calls == 0);
    assert(dev.priv.ap_wait_active == 1);

    /* While Station.State is "disconnecting", finding the AP must NOT advance
     * stage 1 (avoiding iwd netdev_disconnect() -EINPROGRESS / NO_SECRETS). */
    mock_now_msec = 12000;
    mock_found_ap = &dummy_ap;
    dummy_station.station_state = &v_st_disconnecting;
    get_ordered_networks_cb(NULL, NULL, &dev);
    assert(dev.priv.ap_wait_id != 0);
    assert(dev.parent.stage1_scheduled == 0);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);

    /* While Station.State is "connecting" to the SAME target AP (/ap/1),
     * finding the AP must keep waiting so Network.Connect() is not called
     * mid-authentication (iwd 3.12 returns immediate success before auth
     * completes). Once iwd reaches "connected", stage 1 wakes cleanly. */
    dummy_station.station_state = &v_st_connecting;
    dummy_station.connected_network = &v_cn_target;
    get_ordered_networks_cb(NULL, NULL, &dev);
    assert(dev.priv.ap_wait_id != 0);
    assert(dev.parent.stage1_scheduled == 0);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    dummy_station.station_state = &v_st_connected;
    state_changed(&dev, "connected");
    assert(dev.parent.disconnects_sent == 0);
    assert(dev.parent.assumed_calls == 0);
    assert(dev.priv.ap_wait_id == 0);
    assert(dev.parent.stage1_scheduled == 1);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);
    assert(dev.priv.ap_wait_deadline_msec == 0);
    assert(dev.priv.ap_wait_active == 0);

    /* While Station.State is "connecting" to a DIFFERENT network (/ap/other,
     * e.g. stalled iwd DHCP), finding the requested AP (/ap/1) advances
     * immediately so iwd's station_disconnect_onconnect() switches to it. */
    dev.parent.stage1_scheduled = 0;
    mock_found_ap = NULL;
    mock_now_msec = 13000;
    dummy_station.station_state = &v_st_connecting;
    dummy_station.connected_network = &v_cn_other;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    mock_found_ap = &dummy_ap;
    get_ordered_networks_cb(NULL, NULL, &dev);
    assert(dev.parent.disconnects_sent == 0);
    assert(dev.parent.assumed_calls == 0);
    assert(dev.priv.ap_wait_id == 0);
    assert(dev.priv.ap_wait_scan_id == 0);
    assert(dev.parent.stage1_scheduled == 1);
    assert(dev.priv.ap_wait_active == 1);
    state_changed(&dev, "connected");
    assert(dev.parent.disconnects_sent == 0);
    assert(dev.parent.assumed_calls == 0);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);
    assert(dev.priv.ap_wait_deadline_msec == 0);
    assert(dev.priv.ap_wait_active == 0);

    /* Station transitioning from "disconnecting" -> "disconnected" wakes stage 1. */
    dev.priv.iwd_autoconnect = 0;
    dev.parent.stage1_scheduled = 0;
    dummy_station.station_state = &v_st_disconnecting;
    mock_found_ap = &dummy_ap;
    mock_now_msec = 15000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.priv.ap_wait_id != 0);
    dummy_station.station_state = &v_st_disconnected;
    state_changed(&dev, "disconnected");
    assert(dev.priv.ap_wait_id == 0);
    assert(dev.parent.stage1_scheduled == 1);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);

    /* Assumed activations (priv->assumed_ac != NULL) proceed even when "disconnecting". */
    NMActiveConnection dummy_assumed_ac;
    dev.priv.assumed_ac = &dummy_assumed_ac;
    dummy_station.station_state = &v_st_disconnecting;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);
    dev.priv.assumed_ac = NULL;
    dummy_station.station_state = &v_st_disconnected;

    /* Timeout regression under wifi.iwd.autoconnect=true: after 15 s SSID_NOT_FOUND
     * timeout, FAILED -> deactivate() skips Station.Disconnect() so iwd fallback
     * stays connected, and DISCONNECTED schedules idle assume (which runs when
     * no manual activation takes over). */
    dev.priv.iwd_autoconnect = 1;
    dev.parent.autoconnect_blocked = 0;
    dev.parent.disconnects_sent = 0;
    dev.parent.assumed_calls = 0;
    mock_found_ap = NULL;
    mock_now_msec = 20000;
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    dummy_station.station_state = &v_st_connected;
    dummy_station.connected_network = &v_cn_other;
    state_changed(&dev, "connected");
    assert(dev.parent.disconnects_sent == 0);
    mock_now_msec = 35000;
    assert(wait_timer_cb(wait_timer_ud) == G_SOURCE_REMOVE);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_FAILURE);
    assert(fail_reason == NM_DEVICE_STATE_REASON_SSID_NOT_FOUND);
    assert(dev.priv.ap_wait_id == 0 && dev.priv.ap_wait_deadline_msec == 0);
    assert(dev.priv.ap_wait_active == 1);
    dev.parent.state = NM_DEVICE_STATE_FAILED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_FAILED,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_SSID_NOT_FOUND);
    assert(dev.priv.ap_wait_failed == 1);
    /* During FAILED -> DISCONNECTED cleanup, deactivate() skips send_disconnect(). */
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    dev.parent.req = NULL;
    deactivate(NM_DEVICE(&dev));
    assert(dev.parent.disconnects_sent == 0);
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_FAILED, NM_DEVICE_STATE_REASON_NONE);
    assert(dev.priv.ap_wait_assume_id != 0);
    assert(dev.parent.assumed_calls == 0);
    assert(assume_idle_cb(assume_idle_ud) == G_SOURCE_REMOVE);
    assert(dev.parent.assumed_calls == 1);
    assert(dev.priv.ap_wait_active == 0 && dev.priv.ap_wait_failed == 0);

    /* Queued manual activation C arriving in the FAILED -> DISCONNECTED window
     * enters PREPARE synchronously inside _set_state_full(DISCONNECTED) and
     * cancels the idle fallback assume so fallback B never overrides C. */
    dev.parent.req = &req;
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.assumed_calls = 0;
    dev.parent.disconnects_sent = 0;
    mock_now_msec = 36000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    state_changed(&dev, "connected");
    mock_now_msec = 51000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_FAILURE);
    dev.parent.state = NM_DEVICE_STATE_FAILED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_FAILED,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_SSID_NOT_FOUND);
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_FAILED, NM_DEVICE_STATE_REASON_NONE);
    assert(dev.priv.ap_wait_assume_id != 0);
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_PREPARE,
                         NM_DEVICE_STATE_DISCONNECTED, NM_DEVICE_STATE_REASON_NEW_ACTIVATION);
    assert(dev.priv.ap_wait_assume_id == 0);
    assert(dev.parent.assumed_calls == 0);

    /* Round-5 #1 regression: queued join C ALSO times out while fallback B
     * stayed connected (no new State signal).  Live Station.State query must
     * still schedule the idle fallback assume and recover IP on B. */
    mock_now_msec = 52000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    mock_now_msec = 67000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_FAILURE);
    assert(fail_reason == NM_DEVICE_STATE_REASON_SSID_NOT_FOUND);
    dev.parent.state = NM_DEVICE_STATE_FAILED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_FAILED,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_SSID_NOT_FOUND);
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    dev.parent.req = NULL;
    deactivate(NM_DEVICE(&dev));
    assert(dev.parent.disconnects_sent == 0);
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_FAILED, NM_DEVICE_STATE_REASON_NONE);
    assert(dev.priv.ap_wait_assume_id != 0);
    assert(assume_idle_cb(assume_idle_ud) == G_SOURCE_REMOVE);
    assert(dev.parent.assumed_calls == 1);
    dev.parent.req = &req;

    /* Superseding manual activation C during A's PREPARE wait while iwd is
     * connected to fallback B goes through DEACTIVATING (NEW_ACTIVATION):
     * deactivate_async() calls Station.Disconnect() to drop fallback B,
     * unsolicited connects during DEACTIVATING are ignored, and DISCONNECTED
     * does NOT assume B. */
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.disconnects_sent = 0;
    dev.parent.assumed_calls = 0;
    mock_now_msec = 70000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    state_changed(&dev, "connected");
    dev.parent.state = NM_DEVICE_STATE_DEACTIVATING;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DEACTIVATING,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_NEW_ACTIVATION);
    assert(dev.priv.ap_wait_active == 1 && dev.priv.ap_wait_failed == 0);
    state_changed(&dev, "connected");
    assert(dev.parent.assumed_calls == 0);
    deactivate_async(NM_DEVICE(&dev), &dummy_cancellable, &dev);
    assert(dev.priv.ap_wait_active == 0);
    assert(dev.parent.disconnects_sent == 1);
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_DEACTIVATING, NM_DEVICE_STATE_REASON_NEW_ACTIVATION);
    assert(dev.priv.ap_wait_assume_id == 0 && dev.parent.assumed_calls == 0);

    /* User canceling profile A via `nmcli connection down` (USER_REQUESTED)
     * while iwd is actively "connecting" still calls Station.Disconnect() so
     * the canceled in-progress join stops cleanly. */
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.autoconnect_blocked = 0;
    dev.parent.disconnects_sent = 0;
    dev.parent.assumed_calls = 0;
    dummy_station.station_state = &v_st_connecting;
    mock_now_msec = 75000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    dev.parent.state = NM_DEVICE_STATE_DEACTIVATING;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DEACTIVATING,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_USER_REQUESTED);
    deactivate_async(NM_DEVICE(&dev), &dummy_cancellable, &dev);
    assert(dev.parent.disconnects_sent == 1);
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_DEACTIVATING, NM_DEVICE_STATE_REASON_USER_REQUESTED);
    assert(dev.priv.ap_wait_assume_id == 0 && dev.parent.assumed_calls == 0);

    /* Round-5 #4 regression: canceling a PREPARE scan-wait (`nmcli connection down`,
     * device autoconnect NOT blocked) while iwd is ALREADY "disconnected" must NOT
     * call Station.Disconnect() (which would disable iwd station->autoconnect),
     * while explicit `nmcli device disconnect` (autoconnect_blocked != 0) STILL calls it. */
    dummy_station.station_state = &v_st_disconnected;
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.autoconnect_blocked = 0;
    dev.parent.disconnects_sent = 0;
    mock_now_msec = 78000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    dev.parent.state = NM_DEVICE_STATE_DEACTIVATING;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DEACTIVATING,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_USER_REQUESTED);
    deactivate_async(NM_DEVICE(&dev), &dummy_cancellable, &dev);
    assert(dev.parent.disconnects_sent == 0);
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_DEACTIVATING, NM_DEVICE_STATE_REASON_USER_REQUESTED);

    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.autoconnect_blocked = 1;
    dev.parent.disconnects_sent = 0;
    mock_now_msec = 79000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    dev.parent.state = NM_DEVICE_STATE_DEACTIVATING;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DEACTIVATING,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_USER_REQUESTED);
    deactivate_async(NM_DEVICE(&dev), &dummy_cancellable, &dev);
    assert(dev.parent.disconnects_sent == 1);
    dev.parent.autoconnect_blocked = 0;
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_DEACTIVATING, NM_DEVICE_STATE_REASON_USER_REQUESTED);

    /* Once not waiting in DISCONNECTED, unsolicited iwd connect assumes normally. */
    state_changed(&dev, "connecting");
    assert(dev.parent.assumed_calls == 1);

    /* Round-5 #2 regression: scan wait starts at t=80s (15s scan deadline -> 95s);
     * at t=94s iwd finds the target AP and begins authenticating ("connecting").
     * ap_wait_check() must switch to a fresh 30s settle window (deadline -> 124s)
     * so authentication still running at t=96s does NOT time out prematurely, and
     * completes cleanly when iwd reports "connected" at t=99s. */
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.disconnects_sent = 0;
    dev.parent.assumed_calls = 0;
    dev.parent.stage1_scheduled = 0;
    mock_found_ap = NULL;
    dummy_station.station_state = &v_st_disconnected;
    mock_now_msec = 80000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.priv.ap_wait_deadline_msec == 95000 && dev.priv.ap_wait_for_settle == 0);
    mock_now_msec = 94000;
    mock_found_ap = &dummy_ap;
    dummy_station.station_state = &v_st_connecting;
    dummy_station.connected_network = &v_cn_target;
    ap_wait_check(&dev);
    assert(dev.priv.ap_wait_for_settle == 1);
    assert(dev.priv.ap_wait_deadline_msec == 124000);
    assert(dev.parent.stage1_scheduled == 0);
    mock_now_msec = 96000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    mock_now_msec = 99000;
    dummy_station.station_state = &v_st_connected;
    state_changed(&dev, "connected");
    assert(dev.parent.stage1_scheduled == 1);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);
    assert(dev.priv.ap_wait_for_settle == 0 && dev.priv.ap_wait_deadline_msec == 0);

    /* Stalled same-AP connecting timeout (full 30s settle window) -> SUPPLICANT_TIMEOUT
     * (NOT SSID_NOT_FOUND), so deactivate() DOES send Station.Disconnect(). */
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.parent.disconnects_sent = 0;
    dev.parent.assumed_calls = 0;
    mock_found_ap = &dummy_ap;
    dummy_station.station_state = &v_st_connecting;
    dummy_station.connected_network = &v_cn_target;
    mock_now_msec = 130000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.priv.ap_wait_deadline_msec == 160000);
    mock_now_msec = 160000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_FAILURE);
    assert(fail_reason == NM_DEVICE_STATE_REASON_SUPPLICANT_TIMEOUT);
    dev.parent.state = NM_DEVICE_STATE_FAILED;
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_FAILED,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_SUPPLICANT_TIMEOUT);
    assert(dev.priv.ap_wait_failed == 0);
    dev.parent.state = NM_DEVICE_STATE_DISCONNECTED;
    deactivate(NM_DEVICE(&dev));
    assert(dev.parent.disconnects_sent == 1);
    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_FAILED, NM_DEVICE_STATE_REASON_NONE);
    assert(dev.priv.ap_wait_assume_id == 0 && dev.parent.assumed_calls == 0);
    dummy_station.station_state = &v_st_disconnected;

    /* Timeout expiry -> fails with SSID_NOT_FOUND and clears deadline. */
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    dev.priv.iwd_autoconnect = 0;
    mock_found_ap = NULL;
    dev.priv.scan_requested = 0;
    dev.parent.stage1_scheduled = 0;
    mock_now_msec = 30000;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    assert(dev.priv.ap_wait_deadline_msec == 45000);
    mock_now_msec = 45000;
    assert(wait_timer_cb(wait_timer_ud) == G_SOURCE_REMOVE);
    assert(dev.parent.stage1_scheduled == 1);
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_FAILURE);
    assert(fail_reason == NM_DEVICE_STATE_REASON_SSID_NOT_FOUND);
    assert(dev.priv.ap_wait_deadline_msec == 0);

    /* Lifecycle regression: cancellation while iwd Station.State == "disconnected"
     * leaves PREPARE -> clears wait timer, scan retry timer, and deadline. */
    mock_now_msec = 50000;
    dev.priv.scan_requested = 0;
    dev.parent.state = NM_DEVICE_STATE_PREPARE;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    scan_cb(NULL, NULL, &dev);
    assert(dev.priv.ap_wait_id != 0 && dev.priv.ap_wait_scan_id != 0);

    device_state_changed(NM_DEVICE(&dev), NM_DEVICE_STATE_DISCONNECTED,
                         NM_DEVICE_STATE_PREPARE, NM_DEVICE_STATE_REASON_NONE);
    assert(dev.priv.ap_wait_id == 0);
    assert(dev.priv.ap_wait_scan_id == 0);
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

    /* Network add event wakes postponed stage 1 via ap_wait_check; cleanup and dispose clear timers. */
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
    assert(dev.priv.ap_wait_id == 0 && dev.priv.ap_wait_scan_id == 0 && dev.priv.ap_wait_deadline_msec == 0);

    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_POSTPONE);
    dispose((GObject *)&dev);
    assert(dev.priv.ap_wait_id == 0 && dev.priv.ap_wait_scan_id == 0 && dev.priv.ap_wait_deadline_msec == 0);

    /* Unknown hidden network takes add_new path immediately without postponing. */
    NMSettingsConnection sett_hidden = {
        .conn = { .wireless = { .hidden = 1 }, .ssid = "hidden-new", .security = NM_IWD_NETWORK_SECURITY_PSK },
    };
    req.applied = &sett_hidden.conn;
    req.sett_conn = &sett_hidden;
    assert(act_stage1_prepare(NM_DEVICE(&dev), &fail_reason) == NM_ACT_STAGE_RETURN_SUCCESS);
    assert(dev.priv.ap_wait_id == 0 && dev.priv.ap_wait_deadline_msec == 0);

    (void) _nm_device_iwd_get_aps;
    (void) is_ap_known_network;
    (void) initial_check_assume;
    (void) wifi_secrets_get_one;
    (void) schedule_periodic_scan;
    (void) check_scanning_prohibited;

    /* --- 0103: zero-timestamp connected-known-network check + transient connect retry --- */
    assert(can_auto_connect(NM_DEVICE(&dev), &sett_known, NULL) == TRUE);
    assert(can_auto_connect(NM_DEVICE(&dev), &sett_untested_empty, NULL) == FALSE);
    assert(can_auto_connect(NM_DEVICE(&dev), &sett_untested_none, NULL) == FALSE);
    assert(can_auto_connect(NM_DEVICE(&dev), &sett_unknown, NULL) == FALSE);

    /* AUTOCONNECT + known + !iwd_autoconnect + !secrets_requested + finite retries > 1 -> retry */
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

    /* Infinite retries (autoconnect-retries=0 -> NM_AUTOCONNECT_RETRIES_FOREVER) -> NO_SECRETS */
    mock_retries = NM_AUTOCONNECT_RETRIES_FOREVER;
    network_connect_cb(NULL, NULL, &dev);
    assert(dev.parent.last_failed_reason == NM_DEVICE_STATE_REASON_NO_SECRETS);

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

    puts("PASS: 0102/0103 Aurora iwd scan-wait/retry, unsolicited-connect guard, and known-network retry");
    return 0;
}
__TEST_0102_0103__

for t in test_0002 test_0003 test_0101 test_0102_0103; do
  gcc -O2 -Wall -Wextra -Werror -I"$scratch" "$scratch/${t}.c" -o "$scratch/${t}"
  out=$("$scratch/${t}")
  printf '%s\n' "$out"
  grep -Fq 'PASS:' <<<"$out"
done
