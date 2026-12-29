/*
 * CentralGateway.ino  --  Smart Shops WSN central ESP32 gateway firmware.
 *
 * Authoritative spec: Mohamed Hesham, "WSN and Communication Design
 * Specification v2.0 (Corrected)", 10 October 2026.
 *
 * Implementer: Mohamed Alaa.
 *
 * The gateway has two independent communication responsibilities:
 *   1) Receive, validate, ACK, and deduplicate shop-node packets over ESP-NOW.
 *   2) Forward newly-accepted readings to the laptop's Flask backend over Wi-Fi / HTTP.
 *
 * These two responsibilities are deliberately decoupled. ESP-NOW ACK confirms
 * gateway-level acceptance only (Hesham §9.3). It does NOT confirm database
 * storage. HTTP forwarding happens asynchronously from a bounded queue and
 * never blocks ESP-NOW reception (Hesham §9.5, DECISION_LOG.md D-10).
 *
 * Arduino-ESP32 Core target: v3.x (verified against v3.3.12).
 * The ESP-NOW recv callback uses the v3.x signature:
 *   void cb(const esp_now_recv_info_t*, const uint8_t*, int)
 *
 * Wire encoding: compact JSON via ArduinoJson (see PacketContract.h).
 * HTTP contract selected by Alaa is documented in
 * docs/ALAA_TO_HOSSAM_API_CONTRACT.md.
 */

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClient.h>
#include <HTTPClient.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <time.h>
#include <math.h>
#include <ArduinoJson.h>
#include "GatewayConfig.h"
#include "WsnMac.h"
#include "WifiRadio.h"
#include "PacketContract.h"
#include "ControlContract.h"

// ===========================================================================
// HTTP outcome enum (declared early so the Arduino preprocessor can
// auto-generate prototypes for doPost() that uses this type).
// Defect B fix: distinguish SUCCESS / PERMANENT_FAILURE / TRANSIENT_FAILURE
// so the queue caller can decide whether to retry, drop, or pop the job.
// ===========================================================================
enum class HttpOutcome : uint8_t {
    SUCCESS                 = 0,  // 200 or 201 -- pop, continue immediately
    PERMANENT_FAILURE       = 1,  // 400/422/401/403/404 -- pop (drop), continue
    TRANSIENT_FAILURE       = 2,  // 500/502/503/504, timeout, connection refused
};

// ===========================================================================
// CONTROL-PLANE: forward-declared early so the Arduino preprocessor can
// auto-generate prototypes for findInflight()/allocInflight() which return
// InflightCommand*. The actual functions are defined in the control-plane
// section near the bottom of this file.
// ===========================================================================
struct ControlCommand;   // forward decl (real definition in ControlContract.h)

struct InflightCommand {
    bool            active;
    ControlCommand  cmd;
    uint8_t         attempts;       // 1 initial + CONTROL_DISPATCH_MAX_RETRIES retries
    bool            cmd_ack_received; // node received the command (application-level fast ACK)
    uint32_t        dispatched_at_ms; // dispatch time, or receipt-ACK time after CMD_ACK
};

// ===========================================================================
// MAC + per-shop tracking
// ===========================================================================
struct ShopPeer {
    uint8_t   mac[6];
    bool      mac_set;       // false while still 00:00:00:00:00:00 placeholder
    uint32_t  last_valid_ms; // last accepted packet or valid duplicate received from this shop
    bool      online;
    // bounded dedup ring (last DEDUP_WINDOW_PER_SHOP sequence numbers)
    uint16_t  seen_seq[DEDUP_WINDOW_PER_SHOP];
    uint8_t   seen_count;
    uint8_t   seen_head;     // ring write head
};

ShopPeer g_shops[3];   // index 0 == shop_id 1, etc.

// Active/passive redundancy state. Gateway 1 is preferred primary; Gateway 2
// takes over after 15 s without Gateway 1 heartbeats. The two boards run the
// same firmware with different GATEWAY_ID and PEER_GATEWAY_MAC settings.
uint8_t g_own_mac[6] = {0,0,0,0,0,0};          // this gateway's real STA MAC (validated)
uint8_t g_peer_gateway_mac[6] = {0,0,0,0,0,0};
bool g_peer_gateway_mac_set = false;
bool g_is_active = false;
uint32_t g_active_since_ms = 0;        // when this gateway last became ACTIVE
uint8_t  g_peer_hb_consecutive = 0;    // consecutive peer heartbeats (each within the failover timeout)
bool     g_force_heartbeat = false;    // send a heartbeat immediately (role change)
bool     g_split_brain_warned = false;
bool g_peer_heartbeat_seen = false;
bool g_peer_reports_active = false;
uint32_t g_gateway_started_ms = 0;
uint32_t g_last_peer_heartbeat_ms = 0;
uint32_t g_last_heartbeat_sent_ms = 0;
uint32_t g_gateway_heartbeat_seq = 0;
SensorPacket g_standby_latest[3];
bool g_standby_have_latest[3] = {false, false, false};

void enqueueReading(const SensorPacket& p);
void enqueueStatus(uint8_t shop_id, const String& kind);

uint32_t g_last_time_sync_ms  = 0;
uint32_t g_last_http_retry_ms = 0;

// ===========================================================================
// Bounded HTTP forward queue (D-10, in RAM)
// ===========================================================================
struct HttpJob {
    bool     active;
    bool     is_status;       // false = reading; true = node-status
    SensorPacket packet;      // valid only when is_status==false
    uint8_t  shop_id;         // valid for both
    String   status_kind;     // "ONLINE" or "OFFLINE" when is_status==true
    uint32_t enq_ms;          // enqueue time (informational; never changes)
    // Defect D (online/offline event idempotency) FIX:
    // The event_at timestamp is captured ONCE at enqueue time and reused
    // on every retry. The previous version recomputed time(nullptr) at
    // every HTTP attempt, which produced a different event_at on each
    // retry -- breaking backend idempotency (UNIQUE(shop_id, status, event_at)
    // could not deduplicate). Now the event_at is stable across retries.
    uint32_t event_at_epoch;   // captured at enqueue; valid for is_status
    // Defect A (HTTP queue throughput) FIX:
    // Separate "last attempt time" so the backoff check distinguishes
    // "never attempted" (0) from "attempted recently" (some millis value).
    // Without this, a newly-enqueued job's first attempt would be delayed
    // by HTTP_RETRY_INTERVAL_MS, which would stall the queue.
    uint32_t last_attempt_ms;  // 0 = never attempted; otherwise = last failure time
};

static HttpJob g_http_queue[HTTP_QUEUE_CAPACITY];
static uint8_t g_http_head = 0;     // pop head
static uint8_t g_http_tail = 0;     // push tail
static uint8_t g_http_count = 0;

static uint32_t g_http_dropped_overflow = 0;
static uint32_t g_http_attempts = 0;
static uint32_t g_http_failures = 0;
static uint32_t g_http_successes = 0;

// ===========================================================================
// Tiny critical section helper (Arduino-ESP32 v3.x spinlock pattern).
//
// The old `portENTER_CRITICAL_NESTED()` / `portEXIT_CRITICAL_NESTED()` macros
// were removed in Arduino-ESP32 Core v3.x. The documented replacement is the
// portMUX_TYPE spinlock pattern with portENTER_CRITICAL / portEXIT_CRITICAL.
// ===========================================================================
static portMUX_TYPE g_critical_mux = portMUX_INITIALIZER_UNLOCKED;

inline uint32_t enterCS() {
    portENTER_CRITICAL(&g_critical_mux);
    return 0;
}
inline void exitCS(uint32_t /*prev*/) {
    portEXIT_CRITICAL(&g_critical_mux);
}

// ===========================================================================
// Async ESP-NOW receive path
// ===========================================================================
// The callback does the MINIMUM work: copy the payload into a small static
// buffer and enqueue a processing job. All validation/ACK/forwarding happens
// in the main loop. This keeps the callback non-blocking (Hesham §9.5).
//
// We use a small ring of pending receive events that the main loop drains.

struct RecvEvent {
    bool     used;
    uint8_t  src_mac[6];
    uint8_t  data[ESPNOW_PAYLOAD_LIMIT_BYTES + 1];
    int      data_len;
    int8_t   rssi;       // RSSI of the received frame (0 if unavailable)
};
static int8_t g_rx_rssi = 0;     // RSSI of the frame currently being processed

#define RECV_RING_SIZE  8
static RecvEvent g_recv_ring[RECV_RING_SIZE];
static volatile uint8_t g_recv_head = 0;
static volatile uint8_t g_recv_tail = 0;

void onEspNowRecv(const esp_now_recv_info_t* recv_info, const uint8_t* data, int len) {
    if (!recv_info || !data || len <= 0 || len > (int)ESPNOW_PAYLOAD_LIMIT_BYTES) return;

    // Drop if ring is full (rare; would only happen if main loop is stuck)
    uint8_t head = g_recv_head;
    uint8_t next_head = (uint8_t)((head + 1) % RECV_RING_SIZE);
    if (next_head == g_recv_tail) {
        // ring full -- drop oldest by advancing tail
        g_recv_tail = (uint8_t)((g_recv_tail + 1) % RECV_RING_SIZE);
    }
    RecvEvent& ev = g_recv_ring[head];
    memcpy(ev.src_mac, recv_info->src_addr, 6);
    memcpy(ev.data, data, len);
    ev.data[len] = 0;     // null-terminate for safe JSON parse
    ev.data_len = len;
    ev.rssi = recv_info->rx_ctrl ? (int8_t)recv_info->rx_ctrl->rssi : 0;
    ev.used = true;
    g_recv_head = next_head;
}

// Arduino-ESP32 Core 3.x send-callback signature (verified against v3.3.12):
//   typedef void (*esp_now_send_cb_t)(
//       const esp_now_send_info_t* tx_info, esp_now_send_status_t status);
volatile uint8_t g_peer_radio_last   = 0;   // radio result of last heartbeat to peer gateway: 0 none, 1 OK, 2 FAIL
volatile uint8_t g_peer_radio_logged = 0;

// ---------------------------------------------------------------------------
// Node-bound TX queue (ACK / TIME_SYNC / CMD).
//   * non-blocking: nothing in the main loop calls delay() to space frames;
//   * serialized: one frame in flight, next released on its send callback;
//   * the G2 ACK offset (GATEWAY2_ACK_OFFSET_MS) is a due-time, not a delay();
//   * every ACK's MAC-level result is logged, so "gateway sent the ACK but the
//     node's radio never acknowledged it" is distinguishable from "gateway
//     never sent an ACK".
// ---------------------------------------------------------------------------
enum GwTxKind : uint8_t { GWTX_ACK = 1, GWTX_TIMESYNC = 2, GWTX_CMD = 3 };
#define GW_TXQ_SIZE 12
struct GwTxJob {
    bool     used;
    bool     sent;       // handed to esp_now_send; buffer kept until its callback
    uint8_t  kind;
    uint8_t  shop_id;
    uint16_t seq;
    uint16_t len;
    uint32_t due_ms;
    uint32_t order;
    uint8_t  dest[6];
    uint8_t  data[ESPNOW_PAYLOAD_LIMIT_BYTES];
};
static GwTxJob            g_gw_txq[GW_TXQ_SIZE];
static uint32_t           g_gw_tx_order = 0;
static volatile bool      g_gw_tx_inflight = false;
static volatile int8_t    g_gw_tx_result = 0;          // 0 none, 1 radio OK, 2 radio FAIL (set by callback)
static uint8_t            g_gw_tx_dest[6];
static uint8_t            g_gw_tx_kind = 0;
static uint8_t            g_gw_tx_shop = 0;
static uint16_t           g_gw_tx_seq = 0;
static uint32_t           g_gw_tx_since = 0;
static int8_t             g_gw_tx_job = -1;
static uint32_t           g_gw_ack_radio_ok = 0, g_gw_ack_radio_fail = 0;

// Arduino-ESP32 Core 3.x send-callback signature (as documented in the source
// comments against v3.3.12; NOT compiled by the author of this change):
//   typedef void (*esp_now_send_cb_t)(const esp_now_send_info_t*, esp_now_send_status_t);
void onEspNowSent(const esp_now_send_info_t* tx_info, esp_now_send_status_t status) {
    if (!tx_info || !tx_info->des_addr) return;
    bool ok = (status == ESP_NOW_SEND_SUCCESS);
    if (g_peer_gateway_mac_set && memcmp(tx_info->des_addr, g_peer_gateway_mac, 6) == 0) {
        g_peer_radio_last = ok ? 1 : 2;        // heartbeat result; logged on change from the main loop
        return;
    }
    if (g_gw_tx_inflight && memcmp(tx_info->des_addr, g_gw_tx_dest, 6) == 0) {
        g_gw_tx_result = ok ? 1 : 2;           // consumed (and logged) by tickGwTx()
    }
}

bool gwQueueSend(const uint8_t dest[6], const uint8_t* data, size_t len,
                 uint8_t kind, uint8_t shop_id, uint16_t seq, uint32_t delay_ms) {
    if (!data || len == 0 || len > ESPNOW_PAYLOAD_LIMIT_BYTES) return false;
    uint32_t cs = enterCS();
    for (uint8_t i = 0; i < GW_TXQ_SIZE; i++) {
        if (g_gw_txq[i].used) continue;
        GwTxJob& j = g_gw_txq[i];
        memcpy(j.dest, dest, 6);
        memcpy(j.data, data, len);
        j.len = (uint16_t)len; j.kind = kind; j.shop_id = shop_id; j.seq = seq;
        j.due_ms = millis() + delay_ms;
        j.order = ++g_gw_tx_order;
        j.sent = false;
        j.used = true;
        exitCS(cs);
        return true;
    }
    exitCS(cs);
    Serial.printf("[GW][TX] node-bound TX queue full -- dropped kind=%u shop=%u seq=%u\n",
                  (unsigned)kind, (unsigned)shop_id, (unsigned)seq);
    return false;
}

// Call every loop iteration (and between blocking HTTP stages). Never blocks.
void tickGwTx(uint32_t now_ms) {
    if (g_gw_tx_inflight) {
        int8_t r = g_gw_tx_result;
        bool timed_out = ((uint32_t)(now_ms - g_gw_tx_since) >= 300UL);
        if (r == 0 && !timed_out) return;
        if (g_gw_tx_kind == GWTX_ACK) {
            if (r == 1)      { g_gw_ack_radio_ok++;   Serial.printf("[GW][ACK] shop=%u seq=%u sent; node radio acknowledged it (radio=OK)\n", (unsigned)g_gw_tx_shop, (unsigned)g_gw_tx_seq); }
            else if (r == 2) { g_gw_ack_radio_fail++; Serial.printf("[GW][ACK] shop=%u seq=%u sent; node radio did NOT acknowledge it (radio=FAIL: node busy/deaf, wrong channel, or out of range) -- node will retry, we will re-ACK\n", (unsigned)g_gw_tx_shop, (unsigned)g_gw_tx_seq); }
            else             { Serial.printf("[GW][ACK] shop=%u seq=%u: no send-callback within 300 ms\n", (unsigned)g_gw_tx_shop, (unsigned)g_gw_tx_seq); }
        } else if (r == 2) {
            char m[18]; wsnMacFormat(g_gw_tx_dest, m, sizeof(m));
            Serial.printf("[GW][RADIO] send failure to %s kind=%u (peer radio did not acknowledge: powered off / wrong channel / not registered?)\n", m, (unsigned)g_gw_tx_kind);
        }
        g_gw_tx_inflight = false;
        g_gw_tx_result = 0;
        if (g_gw_tx_job >= 0) { g_gw_txq[g_gw_tx_job].used = false; g_gw_tx_job = -1; }
    }
    int bi = -1;
    for (uint8_t i = 0; i < GW_TXQ_SIZE; i++) {
        if (!g_gw_txq[i].used || g_gw_txq[i].sent) continue;
        if ((int32_t)(now_ms - g_gw_txq[i].due_ms) < 0) continue;
        if (bi < 0 || g_gw_txq[i].order < g_gw_txq[bi].order) bi = i;
    }
    if (bi < 0) return;
    GwTxJob& j = g_gw_txq[bi];
    memcpy(g_gw_tx_dest, j.dest, 6);
    g_gw_tx_kind = j.kind; g_gw_tx_shop = j.shop_id; g_gw_tx_seq = j.seq;
    g_gw_tx_since = now_ms;
    g_gw_tx_result = 0;
    g_gw_tx_job = (int8_t)bi;
    j.sent = true;
    g_gw_tx_inflight = true;                  // set BEFORE sending: callback may fire immediately
    esp_err_t e = esp_now_send(j.dest, j.data, j.len);
    if (e != ESP_OK) {
        g_gw_tx_inflight = false;
        j.used = false; g_gw_tx_job = -1;
        Serial.printf("[GW][TX] esp_now_send enqueue FAILED err=%d (0x%X) kind=%u shop=%u seq=%u%s\n",
                      (int)e, (unsigned)e, (unsigned)j.kind, (unsigned)j.shop_id, (unsigned)j.seq,
                      (e == ESP_ERR_ESPNOW_NOT_FOUND) ? " -- peer not registered (is that shop's MAC set in GatewayConfig.h?)" : "");
    }
}

// ===========================================================================
// MAC helpers (mirrors ShopNode's, intentionally duplicated so each sketch
// is self-contained in Arduino IDE)
// ===========================================================================
String macToString(const uint8_t m[6]) {
    char buf[18];
    wsnMacFormat(m, buf, sizeof(buf));
    return String(buf);
}

// Strict validation shared with the node (WsnMac.h). Returns true only for a
// real unicast MAC; the all-zero placeholder is rejected.
bool parseMacString(const char* s, uint8_t out[6]) {
    return wsnParseMac(s, out) == WSN_MAC_OK;
}

// ===========================================================================
// Initialize per-shop structures from config
// ===========================================================================
void initShopPeers() {
    const char* shop_macs[3] = { SHOP_1_MAC, SHOP_2_MAC, SHOP_3_MAC };
    for (int i = 0; i < 3; i++) {
        memset(&g_shops[i], 0, sizeof(ShopPeer));
        WsnMacStatus ms = wsnParseMac(shop_macs[i], g_shops[i].mac);
        bool ok = (ms == WSN_MAC_OK);
        if (!ok) memset(g_shops[i].mac, 0, 6);
        g_shops[i].mac_set = ok;
        if (!ok && ms != WSN_MAC_PLACEHOLDER_ZERO) {
            Serial.printf("[GW][CONFIG] SHOP_%d_MAC invalid: %s\n", i + 1, wsnMacStatusText(ms));
        }
        g_shops[i].last_valid_ms = 0;
        // Start ONLINE=false; flips to true on first valid packet. This is
        // the safer convention (Hesham §10) -- a node is "online" only when
        // we have actually heard from it.
        g_shops[i].online = false;
        g_shops[i].seen_count = 0;
        g_shops[i].seen_head = 0;
        for (int k = 0; k < DEDUP_WINDOW_PER_SHOP; k++) g_shops[i].seen_seq[k] = 0;
        Serial.printf("[GW] Shop %d MAC=%s  %s\n",
                      i + 1,
                      macToString(g_shops[i].mac).c_str(),
                      g_shops[i].mac_set ? "(configured)" : "(PLACEHOLDER -- replace in GatewayConfig.h)");
    }
}

// Find a shop by source MAC. Returns shop_id (1..3) or 0 if unknown.
uint8_t shopIdFromMac(const uint8_t mac[6]) {
    for (int i = 0; i < 3; i++) {
        if (!g_shops[i].mac_set) continue;
        if (memcmp(g_shops[i].mac, mac, 6) == 0) return (uint8_t)(i + 1);
    }
    return 0;
}

ShopPeer* shopById(uint8_t shop_id) {
    if (shop_id < 1 || shop_id > 3) return nullptr;
    return &g_shops[shop_id - 1];
}

// ===========================================================================
// Dedup ring per shop (bounded last DEDUP_WINDOW_PER_SHOP)
// ===========================================================================
bool isDuplicate(ShopPeer* shop, uint16_t seq) {
    for (uint8_t i = 0; i < shop->seen_count; i++) {
        if (shop->seen_seq[i] == seq) return true;
    }
    return false;
}

void rememberSeq(ShopPeer* shop, uint16_t seq) {
    shop->seen_seq[shop->seen_head] = seq;
    shop->seen_head = (uint8_t)((shop->seen_head + 1) % DEDUP_WINDOW_PER_SHOP);
    if (shop->seen_count < DEDUP_WINDOW_PER_SHOP) shop->seen_count++;
}

// ===========================================================================
// Wi-Fi + ESP-NOW init
// ===========================================================================
bool registerEspNowPeer(const uint8_t mac[6], const char* label) {
    esp_now_peer_info_t peer;
    memset(&peer, 0, sizeof(peer));
    memcpy(peer.peer_addr, mac, 6);
    peer.channel = 0;              // 0 = follow the current Wi-Fi channel
    peer.ifidx   = WIFI_IF_STA;    // reached through the STA interface
    peer.encrypt = false;          // unencrypted on BOTH sides (node uses encrypt=false too)
    esp_err_t e = esp_now_add_peer(&peer);
    if (e != ESP_OK && e != ESP_ERR_ESPNOW_EXIST) {
        Serial.printf("[GW][ESPNOW] add_peer(%s) FAILED err=%d (0x%X)\n", label, (int)e, (unsigned)e);
        return false;
    }
    return true;
}

bool initWifiAndEspNow() {
    Serial.println(F("[GW][WIFI] bringing up STA mode"));
    wsnWifiInit("GW");

    // Real station MAC -- read AFTER the Wi-Fi driver is started, validated.
    if (!wsnReadStaMac(g_own_mac, "GW")) {
        Serial.println(F("[GW][MAC] FATAL: no valid station MAC."));
        return false;
    }
    Serial.printf("[GW][MAC] this gateway's MAC = %s   (GATEWAY_ID=%u)\n",
                  macToString(g_own_mac).c_str(), (unsigned)GATEWAY_ID);

    // ---- configuration sanity (does not depend on the radio) ----
    for (int i = 0; i < 3; i++) {
        if (!g_shops[i].mac_set) continue;
        if (memcmp(g_shops[i].mac, g_own_mac, 6) == 0) {
            Serial.printf("[GW][CONFIG] SHOP_%d_MAC equals THIS gateway's MAC -- wrong value entered.\n", i + 1);
            return false;
        }
        for (int k = i + 1; k < 3; k++) {
            if (g_shops[k].mac_set && memcmp(g_shops[i].mac, g_shops[k].mac, 6) == 0) {
                Serial.printf("[GW][CONFIG] SHOP_%d_MAC and SHOP_%d_MAC are identical.\n", i + 1, k + 1);
                return false;
            }
        }
    }
    WsnMacStatus peer_status = wsnParseMac(PEER_GATEWAY_MAC, g_peer_gateway_mac);
    g_peer_gateway_mac_set = (peer_status == WSN_MAC_OK);
    if (g_peer_gateway_mac_set && memcmp(g_peer_gateway_mac, g_own_mac, 6) == 0) {
        Serial.println(F("[GW][CONFIG] PEER_GATEWAY_MAC equals THIS gateway's own MAC. It must be the OTHER gateway's MAC."));
        return false;
    }
    if (g_peer_gateway_mac_set) {
        for (int i = 0; i < 3; i++) {
            if (g_shops[i].mac_set && memcmp(g_shops[i].mac, g_peer_gateway_mac, 6) == 0) {
                Serial.printf("[GW][CONFIG] PEER_GATEWAY_MAC equals SHOP_%d_MAC -- wrong value entered.\n", i + 1);
                return false;
            }
        }
    }
    if (!g_peer_gateway_mac_set) {
        if (peer_status != WSN_MAC_PLACEHOLDER_ZERO) {
            Serial.printf("[GW][CONFIG] PEER_GATEWAY_MAC invalid: %s\n", wsnMacStatusText(peer_status));
            return false;
        }
        if (!GATEWAY_ALLOW_STANDALONE) {
            Serial.println(F("[GW][CONFIG] PEER_GATEWAY_MAC is the 00:00:00:00:00:00 placeholder and GATEWAY_ALLOW_STANDALONE=false -- refusing to start."));
            return false;
        }
        Serial.println(F("[GW][HA] PEER_GATEWAY_MAC is the 00:00:00:00:00:00 placeholder."));
        Serial.println(F("[GW][HA] *** REDUNDANCY NOT OPERATIONAL -- enter the other gateway's real MAC in PEER_GATEWAY_MAC (GatewayConfig.h) ***"));
        if (GATEWAY_ID == 1) Serial.println(F("[GW][HA] Gateway 1 will run STANDALONE (no failover)."));
        else                 Serial.println(F("[GW][HA] Gateway 2 will stay PASSIVE and will NOT take over (it cannot know whether Gateway 1 is alive)."));
    }

    // ---- Wi-Fi association (hidden SSID) and channel decision ----
    bool associated = wsnWifiConnectBlocking("GW", WIFI_CONNECT_TIMEOUT_MS);
    wsnSettleRadioChannel("GW", associated);

    // ---- ESP-NOW ----
    esp_err_t ie = esp_now_init();
    if (ie != ESP_OK) {
        Serial.printf("[GW][ESPNOW] esp_now_init() failed err=%d (0x%X)\n", (int)ie, (unsigned)ie);
        return false;
    }
    esp_now_register_send_cb(onEspNowSent);
    esp_now_register_recv_cb(onEspNowRecv);

    // Register each shop as an ESP-NOW peer (using the actual MAC).
    for (int i = 0; i < 3; i++) {
        if (!g_shops[i].mac_set) {
            Serial.printf("[GW][ESPNOW] skipping Shop %d peer registration (MAC is placeholder)\n", i + 1);
            continue;
        }
        char label[8]; snprintf(label, sizeof(label), "Shop%d", i + 1);
        if (registerEspNowPeer(g_shops[i].mac, label)) {
            Serial.printf("[GW][ESPNOW] Shop %d peer registered: %s\n",
                          i + 1, macToString(g_shops[i].mac).c_str());
        }
    }

    // Register the other gateway for heartbeat messages.
    if (g_peer_gateway_mac_set) {
        if (registerEspNowPeer(g_peer_gateway_mac, "peerGW")) {
            Serial.printf("[GW][HA] peer Gateway MAC registered: %s\n", macToString(g_peer_gateway_mac).c_str());
        } else {
            g_peer_gateway_mac_set = false;
            Serial.println(F("[GW][HA] *** REDUNDANCY NOT OPERATIONAL -- peer gateway registration failed ***"));
        }
    }
    Serial.printf("[GW][ESPNOW] ready on channel %d (%s)\n", wsnCurrentChannel(),
                  wsnWifiIsConnected() ? "AP channel -- nodes must be on this channel" : "FALLBACK channel -- NOT associated");
    return true;
}

// ===========================================================================
// Send an application-level ACK (compact JSON, see PacketContract.h).
// ===========================================================================
void sendAck(const uint8_t dest_mac[6], uint8_t shop_id, uint16_t sequence_number) {
    // Both gateways hear each node packet. The standby's ACK is scheduled
    // GATEWAY2_ACK_OFFSET_MS later (non-blocking) so the two ACK frames do not
    // collide at the node. ACKs match on (shop_id, sequence_number).
    String ack = serializeAckToJson(shop_id, sequence_number);
    uint32_t offset = (GATEWAY_ID == 2) ? (uint32_t)GATEWAY2_ACK_OFFSET_MS : 0UL;
    gwQueueSend(dest_mac, (const uint8_t*)ack.c_str(), ack.length(), GWTX_ACK, shop_id, sequence_number, offset);
}

// Send TIME_SYNC to a single node.
void sendTimeSync(const uint8_t dest_mac[6]) {
    uint32_t epoch = (uint32_t)time(nullptr);
    if (epoch < 1700000000) {
        // time() may not be set yet if NTP has not converged. Use 0 as the
        // documented "clock not synchronized" convention (D-03).
        epoch = 0;
    }
    String s = serializeTimeSyncToJson(epoch);
    gwQueueSend(dest_mac, (const uint8_t*)s.c_str(), s.length(), GWTX_TIMESYNC, 0, 0, 0);
    Serial.printf("[GW][TIME] queued TIME_SYNC epoch=%lu to %s\n",
                  (unsigned long)epoch, macToString(dest_mac).c_str());
}

// ===========================================================================
// Active/passive gateway heartbeat and role management
// ===========================================================================
// Policy (see GatewayConfig.h for the tunables):
//   * G1 = preferred primary, G2 = standby. Heartbeat every 2 s, G1 declared
//     unavailable after 15 s without a valid heartbeat.
//   * G2 promotes only on that timeout, and ONLY if a valid PEER_GATEWAY_MAC
//     is configured (otherwise it could not tell "G1 dead" from "not set").
//   * RECOVERY: G2 steps down after N consecutive G1 heartbeats and a minimum
//     active hold time. G1 waits while G2 reports ACTIVE (G2 announces its
//     step-down immediately) and preempts only after a bounded wait.
//   * Only the ACTIVE gateway forwards to Flask / polls commands.
// @HA_LOGIC_BEGIN (extracted verbatim by scripts/test_gateway_ha.cpp)
// 2026-11-26 MQ-135-null forwarding fix: the Backend API contract now accepts
// "mq135_raw_adc": null for Shop 1 (validated alongside 0..4095 for real
// samples), so a warming-up / not-yet-valid MQ-135 must no longer suppress
// the packet's valid temperature, humidity, ACS712, IR-occupancy and fan
// fields. EVERY gateway-ACCEPTED packet (semantic-valid, or Shop 1 waiting
// for its first MQ-135 sample) is backend-forwardable — the former per-packet
// forwardable classifier (which withheld Shop 1 packets without MQ-135) is
// removed. The serialized JSON keeps
// "mq135_raw_adc": null (buildReadingJson / PacketContract emit an explicit
// null, never zero). ACK, dedup, retry and queue behavior unchanged.
static bool peerRecentlyHeard(uint32_t now_ms) {
    return g_peer_heartbeat_seen &&
           (uint32_t)(now_ms - g_last_peer_heartbeat_ms) < GATEWAY_FAILOVER_TIMEOUT_MS;
}

void setGatewayActive(bool active, const char* reason) {
    if (g_is_active == active) return;
    g_is_active = active;
    g_force_heartbeat = true;          // announce the new role to the peer at once
    g_split_brain_warned = false;
    Serial.printf("[GW][HA] ROLE CHANGE: Gateway %u -> %s (%s)\n",
                  (unsigned)GATEWAY_ID, g_is_active ? "ACTIVE" : "PASSIVE", reason);

    if (g_is_active) {
        g_active_since_ms = millis();
        // On takeover, first forward each shop's latest packet cached while
        // passive, then refresh node clocks. This bridges the failover gap.
        // 2026-11-26 fix: a cached Shop 1 packet whose MQ-135 is still null is
        // ALSO forwarded — the Backend accepts "mq135_raw_adc": null, so the
        // failover gap must not drop the shop's valid non-MQ telemetry.
        for (int i = 0; i < 3; i++) {
            if (g_standby_have_latest[i]) {
                enqueueReading(g_standby_latest[i]);
                Serial.printf("[GW][HA] flushing cached reading shop=%u seq=%u\n",
                              (unsigned)(i + 1),
                              (unsigned)g_standby_latest[i].sequence_number);
                enqueueStatus((uint8_t)(i + 1), "ONLINE");
                g_standby_have_latest[i] = false;
            }
            if (g_shops[i].mac_set) sendTimeSync(g_shops[i].mac);
        }
        g_last_time_sync_ms = millis();
    } else {
        // The other gateway owns forwarding. Clear queued jobs and cached
        // packets so stale readings are not replayed on a later promotion.
        uint32_t cs = enterCS();
        g_http_head = 0;
        g_http_tail = 0;
        g_http_count = 0;
        exitCS(cs);
        for (int i = 0; i < 3; i++) g_standby_have_latest[i] = false;
        Serial.println(F("[GW][HA] cleared local pending queue/cache on demotion"));
    }
}

void processPeerHeartbeat(uint8_t peer_id, bool peer_active, uint32_t now_ms) {
    bool consecutive = g_peer_heartbeat_seen &&
                       (uint32_t)(now_ms - g_last_peer_heartbeat_ms) <= GATEWAY_FAILOVER_TIMEOUT_MS;
    g_peer_hb_consecutive = consecutive ? (g_peer_hb_consecutive < 255 ? (uint8_t)(g_peer_hb_consecutive + 1) : (uint8_t)255) : 1;
    g_peer_heartbeat_seen = true;
    g_last_peer_heartbeat_ms = now_ms;
    g_peer_reports_active = peer_active;

    Serial.printf("[GW][HA][HB] peer=%u role=%s consecutive=%u\n",
                  (unsigned)peer_id, g_peer_reports_active ? "ACTIVE" : "PASSIVE",
                  (unsigned)g_peer_hb_consecutive);

    // Recovery: Gateway 2 yields to a recovered Gateway 1, with hysteresis.
    if (GATEWAY_ID == 2 && peer_id == 1 && g_is_active) {
        bool held_long_enough = (uint32_t)(now_ms - g_active_since_ms) >= GATEWAY_MIN_ACTIVE_HOLD_MS;
        if (g_peer_hb_consecutive >= GATEWAY_RECOVERY_HEARTBEATS && held_long_enough) {
            setGatewayActive(false, "primary recovered: consecutive heartbeats received");
        } else {
            Serial.printf("[GW][HA] primary heartbeat heard but staying ACTIVE until %u consecutive (have %u) and %lu ms hold elapsed\n",
                          (unsigned)GATEWAY_RECOVERY_HEARTBEATS, (unsigned)g_peer_hb_consecutive,
                          (unsigned long)GATEWAY_MIN_ACTIVE_HOLD_MS);
        }
    }
    // Gateway 1 never yields (it has priority). If both are ACTIVE, say so.
    if (GATEWAY_ID == 1 && g_is_active && g_peer_reports_active && !g_split_brain_warned) {
        g_split_brain_warned = true;
        Serial.println(F("[GW][HA] WARNING: both gateways report ACTIVE (overlap). Gateway 2 should step down after receiving our heartbeats."));
    }
}

void tickGatewayRole(uint32_t now_ms) {
    static uint32_t last_wait_log_ms = 0;
    if (GATEWAY_ID == 1) {
        if (g_is_active) return;
        // Preferred primary starts after a short grace period, allowing the
        // standby to boot and begin listening before telemetry forwarding starts.
        if ((uint32_t)(now_ms - g_gateway_started_ms) < GATEWAY_PRIMARY_START_GRACE_MS) return;

        if (!g_peer_gateway_mac_set) {
            setGatewayActive(true, "STANDALONE: PEER_GATEWAY_MAC not configured -- redundancy NOT operational");
            return;
        }
        if (peerRecentlyHeard(now_ms) && g_peer_reports_active) {
            // Gateway 2 is currently active. Wait for it to step down (it will
            // after hearing our heartbeats) instead of overlapping with it.
            if ((uint32_t)(now_ms - g_gateway_started_ms) >=
                GATEWAY_PRIMARY_START_GRACE_MS + GATEWAY_PEER_ACTIVE_YIELD_WAIT_MS) {
                setGatewayActive(true, "preempting Gateway 2: it did not step down in time (possible one-way radio link)");
            } else if ((uint32_t)(now_ms - last_wait_log_ms) >= 5000UL) {
                last_wait_log_ms = now_ms;
                Serial.println(F("[GW][HA] Gateway 2 is ACTIVE; Gateway 1 waiting for it to step down before taking over"));
            }
            return;
        }
        setGatewayActive(true, "preferred primary startup");
    } else {
        // GATEWAY_ID == 2 (standby). Without a configured peer it can never
        // verify that Gateway 1 is down, so it must not promote itself.
        if (!g_peer_gateway_mac_set) return;
        if (!g_is_active &&
            (uint32_t)(now_ms - g_last_peer_heartbeat_ms) >= GATEWAY_FAILOVER_TIMEOUT_MS) {
            setGatewayActive(true, "primary heartbeat timeout (15 s)");
        }
    }
}

// Periodic, honest status line: never claims failover works unless the peer
// is configured AND currently heard.
void tickHaStatus(uint32_t now_ms) {
    static uint32_t last_ms = 0;
    if ((uint32_t)(now_ms - last_ms) < 30000UL) return;
    last_ms = now_ms;
    const char* role = g_is_active ? "ACTIVE" : "PASSIVE";
    if (!g_peer_gateway_mac_set) {
        Serial.printf("[GW][HA] status: role=%s  REDUNDANCY NOT OPERATIONAL (PEER_GATEWAY_MAC not configured/registered)%s\n",
                      role, (GATEWAY_ID == 2) ? "  -- G2 will NOT take over" : "  -- running standalone");
    } else if (peerRecentlyHeard(now_ms)) {
        Serial.printf("[GW][HA] status: role=%s  redundancy OPERATIONAL (peer heartbeat %lu ms ago, peer role=%s)\n",
                      role, (unsigned long)(now_ms - g_last_peer_heartbeat_ms),
                      g_peer_reports_active ? "ACTIVE" : "PASSIVE");
    } else {
        Serial.printf("[GW][HA] status: role=%s  redundancy DEGRADED (no peer heartbeat for %lu ms%s)\n",
                      role, (unsigned long)(now_ms - g_last_peer_heartbeat_ms),
                      g_peer_heartbeat_seen ? "" : "; never heard from peer since boot");
    }
}
// @HA_LOGIC_END

void sendGatewayHeartbeat(uint32_t now_ms) {
    if (!g_peer_gateway_mac_set) return;
    if (!g_force_heartbeat &&
        (uint32_t)(now_ms - g_last_heartbeat_sent_ms) < GATEWAY_HEARTBEAT_INTERVAL_MS) return;
    g_force_heartbeat = false;
    g_last_heartbeat_sent_ms = now_ms;

    JsonDocument doc;
    doc["type"] = "GW_HEARTBEAT";
    doc["gateway_id"] = GATEWAY_ID;
    doc["is_active"] = g_is_active;
    doc["sequence"] = g_gateway_heartbeat_seq++;
    doc["uptime_ms"] = now_ms;
    String json;
    serializeJson(doc, json);
    esp_err_t e = esp_now_send(g_peer_gateway_mac, (const uint8_t*)json.c_str(), json.length());
    if (e != ESP_OK) {
        Serial.printf("[GW][HA][HB] send enqueue failed err=%d (0x%X)\n", (int)e, (unsigned)e);
    }
}

// Logs the radio-level result of heartbeats to the peer ONLY when it changes
// (a powered-off peer must not spam the log every 2 s).
void tickPeerRadioStatus() {
    uint8_t cur = g_peer_radio_last;
    if (cur != 0 && cur != g_peer_radio_logged) {
        g_peer_radio_logged = cur;
        if (cur == 1) Serial.println(F("[GW][HA][HB] radio: peer gateway acknowledged our heartbeat frame (radio link OK)"));
        else          Serial.println(F("[GW][HA][HB] radio: peer gateway did NOT acknowledge our heartbeat frame (peer off / other channel / wrong PEER_GATEWAY_MAC)"));
    }
}

bool handleGatewayHeartbeat(const uint8_t src_mac[6], const uint8_t* data, int len) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, data, len);
    if (err || !doc["type"].is<const char*>()) return false;
    const char* type = doc["type"];
    if (strcmp(type, "GW_HEARTBEAT") != 0) return false;

    uint8_t peer_id = doc["gateway_id"] | 0;
    if (!g_peer_gateway_mac_set || memcmp(src_mac, g_peer_gateway_mac, 6) != 0 ||
        peer_id == 0 || peer_id == GATEWAY_ID) {
        Serial.printf("[GW][HA] ignored heartbeat from %s (not the configured peer gateway, or own/invalid gateway_id=%u)\n",
                      macToString(src_mac).c_str(), (unsigned)peer_id);
        return true;
    }
    processPeerHeartbeat(peer_id, doc["is_active"] | false, millis());
    return true;
}

// ===========================================================================
// Bounded HTTP queue (D-10)
// ===========================================================================
bool httpQueuePush(const HttpJob& job) {
    uint32_t cs = enterCS();
    if (g_http_count >= HTTP_QUEUE_CAPACITY) {
        // Overflow. If configured to drop oldest, advance head; else refuse.
        if (HTTP_QUEUE_DROP_ON_OVERFLOW) {
            g_http_head = (uint8_t)((g_http_head + 1) % HTTP_QUEUE_CAPACITY);
            g_http_count--;
            g_http_dropped_overflow++;
            Serial.printf("[GW][HTTP][Q] OVERFLOW -- dropped oldest (total dropped=%lu)\n",
                          (unsigned long)g_http_dropped_overflow);
        } else {
            exitCS(cs);
            return false;
        }
    }
    g_http_queue[g_http_tail] = job;
    g_http_tail = (uint8_t)((g_http_tail + 1) % HTTP_QUEUE_CAPACITY);
    g_http_count++;
    exitCS(cs);
    return true;
}

bool httpQueuePop(HttpJob& out) {
    uint32_t cs = enterCS();
    if (g_http_count == 0) { exitCS(cs); return false; }
    out = g_http_queue[g_http_head];
    g_http_queue[g_http_head].active = false;
    g_http_head = (uint8_t)((g_http_head + 1) % HTTP_QUEUE_CAPACITY);
    g_http_count--;
    exitCS(cs);
    return true;
}

// ===========================================================================
// HTTP forwarding (compact JSON, plain HTTP, 3 s timeout).
// ===========================================================================
String buildReadingJson(const SensorPacket& p) {
    JsonDocument doc;
    doc[Field::K_SHOP_ID]         = p.shop_id;
    doc[Field::K_SEQUENCE_NUMBER] = p.sequence_number;
    doc[Field::K_TIMESTAMP]       = (long)p.timestamp;
    doc[Field::K_CUSTOMERS]      = (long)p.customers;
    if (p.has_current_a)        doc[Field::K_CURRENT_A]        = p.current_a;        else doc[Field::K_CURRENT_A]        = nullptr;
    if (p.has_power_w)         doc[Field::K_POWER_W]          = p.power_w;          else doc[Field::K_POWER_W]          = nullptr;
    if (p.has_temperature_c)   doc[Field::K_TEMPERATURE_C]    = p.temperature_c;    else doc[Field::K_TEMPERATURE_C]    = nullptr;
    if (p.has_humidity_pct)    doc[Field::K_HUMIDITY_PCT]     = p.humidity_pct;     else doc[Field::K_HUMIDITY_PCT]     = nullptr;
    if (p.has_mq135_raw_adc)   doc[Field::K_MQ135_RAW_ADC]    = (long)p.mq135_raw_adc; else doc[Field::K_MQ135_RAW_ADC] = nullptr;
    if (p.has_fan_level)      doc[Field::K_FAN_LEVEL]         = (int)p.fan_level;   else doc[Field::K_FAN_LEVEL]       = nullptr;
    // Smart Logic integration (2026-10-21, §6.3): forward the cumulative IR
    // counters verbatim so the backend/Smart Logic receive them end to end.
    if (p.has_people_in_total)  doc[Field::K_PEOPLE_IN_TOTAL]  = (unsigned long)p.people_in_total;  else doc[Field::K_PEOPLE_IN_TOTAL]  = nullptr;
    if (p.has_people_out_total) doc[Field::K_PEOPLE_OUT_TOTAL] = (unsigned long)p.people_out_total; else doc[Field::K_PEOPLE_OUT_TOTAL] = nullptr;
    String out;
    serializeJson(doc, out);
    return out;
}

String buildStatusJson(uint8_t shop_id, const String& kind, uint32_t at_epoch) {
    JsonDocument doc;
    doc["shop_id"]        = shop_id;
    doc["status"]         = kind;            // "ONLINE" or "OFFLINE"
    doc["event_at"]       = (long)at_epoch;
    String out;
    serializeJson(doc, out);
    return out;
}

void enqueueReading(const SensorPacket& p) {
    HttpJob job;
    job.active      = true;
    job.is_status   = false;
    job.packet      = p;
    job.shop_id     = p.shop_id;
    job.enq_ms      = millis();
    job.event_at_epoch = 0;             // not used for readings
    job.last_attempt_ms = 0;            // 0 = never attempted -> first tick goes through
    httpQueuePush(job);
}

void enqueueStatus(uint8_t shop_id, const String& kind) {
    HttpJob job;
    job.active      = true;
    job.is_status   = true;
    job.shop_id     = shop_id;
    job.status_kind = kind;
    // Defect D fix: capture event_at ONCE at enqueue time.
    uint32_t epoch  = (uint32_t)time(nullptr);
    if (epoch < 1700000000) epoch = 0;
    job.event_at_epoch = epoch;   // stored; reused on every retry
    job.enq_ms      = millis();
    job.last_attempt_ms = 0;      // 0 = never attempted
    httpQueuePush(job);
}

// Defect B (permanent vs transient HTTP errors) FIX:
// Return an explicit category so the caller can decide whether to retry,
// drop, or pop the job. Previously doPost() returned bool and the caller
// treated all failures the same -- so a 400/422 (malformed) job sat at the
// head of the queue forever, blocking everything behind it.
// (HttpOutcome enum class is declared early at the top of the file so the
// Arduino preprocessor can auto-generate prototypes for doPost().)

HttpOutcome doPost(const String& path, const String& body, int& out_http_code) {
    WiFiClient client;
    HTTPClient http;
    String url = String("http://") + LAPTOP_IP + ":" + FLASK_PORT + path;
    if (!http.begin(client, url)) {
        out_http_code = -1;
        Serial.printf("[GW][HTTP] begin failed: local_ip=%s target=%s\n",
                      WiFi.localIP().toString().c_str(), url.c_str());
        return HttpOutcome::TRANSIENT_FAILURE;   // can't even open -- treat as transient
    }
    http.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
    http.setTimeout(HTTP_TIMEOUT_MS);
    http.addHeader(F("Content-Type"), F("application/json"));
    int code = http.POST(body);
    out_http_code = code;
    if (code > 0) {
        String resp = http.getString();   // drain so the connection can be reused
        (void)resp;
    } else {
        // Distinguish transport failures from HTTP 4xx/5xx responses.
        // -1 is typically connection refused; -11 is a read timeout.
        String detail = http.errorToString(code);
        Serial.printf("[GW][HTTP][TRANSPORT] POST %s failed code=%d (%s), WiFi=%d local_ip=%s target=%s\n",
                      path.c_str(), code, detail.c_str(), (int)WiFi.status(),
                      WiFi.localIP().toString().c_str(), url.c_str());
    }
    http.end();

    if (code == 200 || code == 201) {
        return HttpOutcome::SUCCESS;
    }
    // 4xx are permanent client-side errors: the request is malformed or
    // unauthorized. Retrying the same body will not help.
    if (code >= 400 && code < 500) {
        return HttpOutcome::PERMANENT_FAILURE;
    }
    // 5xx and negative transport codes (for example -1 connection refused,
    // -11 read timeout) are transient and remain queued for retry.
    return HttpOutcome::TRANSIENT_FAILURE;
}

// Try the head of the queue.
// Defect A (HTTP queue throughput) FIX:
// The previous version gated EVERY attempt on HTTP_RETRY_INTERVAL_MS,
// including successes. With 3 nodes sending a packet every 10 s, that
// meant the queue drained at most one job every 5 s -- so under any
// reasonable load it would fill up and start dropping. Now:
//   - SUCCESS  -> pop, IMMEDIATELY try the next job (no delay)
//   - PERMANENT -> pop (drop the bad job), IMMEDIATELY try the next
//   - TRANSIENT -> leave in queue, mark last-attempt time, wait
//                  HTTP_RETRY_INTERVAL_MS before retrying the same job
// This keeps the queue flowing during normal operation and only backs
// off when the backend is genuinely unavailable.
//
// Backoff tracking: last_attempt_ms is 0 on a freshly-enqueued job, so
// the backoff check is skipped and the first attempt happens immediately.
// On a TRANSIENT failure we set last_attempt_ms = now, so the next tick
// waits HTTP_RETRY_INTERVAL_MS before retrying the same job.
void tickHttpQueue(uint32_t now_ms) {
    // No Wi-Fi link => do not block the loop (and the failover heartbeat) on
    // HTTP connect timeouts. Jobs stay queued and flush after reconnection.
    if (!wsnWifiIsConnected()) return;
    // Bound the loop so we never get stuck draining a huge queue in one tick.
    // Max 4 jobs per tick (≈ 1 tick = 1 main-loop iteration).
    for (uint8_t i = 0; i < 4; i++) {
        if (g_http_count == 0) return;

        // Look at the head without popping (peek)
        HttpJob job = g_http_queue[g_http_head];

        // Backoff check: if the last attempt on this job was within
        // HTTP_RETRY_INTERVAL_MS, wait. New jobs (last_attempt_ms == 0)
        // are attempted immediately on the first tick.
        if (job.last_attempt_ms != 0 &&
            (now_ms - job.last_attempt_ms) < HTTP_RETRY_INTERVAL_MS) {
            return;   // head of queue is in backoff; try again later
        }

        String path, body;
        if (job.is_status) {
            path = STATUS_ENDPOINT;
            // Defect D fix: use the stored event_at_epoch, not time(nullptr).
            body = buildStatusJson(job.shop_id, job.status_kind, job.event_at_epoch);
        } else {
            path = READINGS_ENDPOINT;
            body = buildReadingJson(job.packet);
        }

        g_http_attempts++;
        int code = 0;
        HttpOutcome outcome = doPost(path, body, code);

        if (outcome == HttpOutcome::SUCCESS) {
            g_http_successes++;
            HttpJob dummy;
            httpQueuePop(dummy);   // remove the completed job
            if (job.is_status) {
                Serial.printf("[GW][HTTP][OK %d] status shop=%u kind=%s\n",
                              code, (unsigned)job.shop_id, job.status_kind.c_str());
            } else {
                Serial.printf("[GW][HTTP][OK %d] reading shop=%u seq=%u\n",
                              code, (unsigned)job.packet.shop_id,
                              (unsigned)job.packet.sequence_number);
            }
            // Defect A fix: SUCCESS -> immediately try the next job (continue loop)
            continue;
        }
        else if (outcome == HttpOutcome::PERMANENT_FAILURE) {
            g_http_failures++;
            HttpJob dummy;
            httpQueuePop(dummy);   // drop the bad job; do not retry forever
            if (job.is_status) {
                Serial.printf("[GW][HTTP][PERM %d] DROPPED status shop=%u kind=%s -- request malformed, will not retry\n",
                              code, (unsigned)job.shop_id, job.status_kind.c_str());
            } else {
                Serial.printf("[GW][HTTP][PERM %d] DROPPED reading shop=%u seq=%u -- request malformed, will not retry\n",
                              code, (unsigned)job.packet.shop_id,
                              (unsigned)job.packet.sequence_number);
            }
            // Defect A fix: PERMANENT -> immediately try the next job (continue loop)
            continue;
        }
        else {   // TRANSIENT_FAILURE
            g_http_failures++;
            // Mark the head-of-queue job's last-attempt time so the backoff
            // check on the next tick waits HTTP_RETRY_INTERVAL_MS. Mutate
            // last_attempt_ms IN PLACE (no pop).
            g_http_queue[g_http_head].last_attempt_ms = now_ms;
            if (job.is_status) {
                Serial.printf("[GW][HTTP][TRANS %d] status shop=%u kind=%s -- will retry in %lu ms (queue=%u)\n",
                              code, (unsigned)job.shop_id, job.status_kind.c_str(),
                              (unsigned long)HTTP_RETRY_INTERVAL_MS, (unsigned)g_http_count);
            } else {
                Serial.printf("[GW][HTTP][TRANS %d] reading shop=%u seq=%u -- will retry in %lu ms (queue=%u)\n",
                              code, (unsigned)job.packet.shop_id,
                              (unsigned)job.packet.sequence_number,
                              (unsigned long)HTTP_RETRY_INTERVAL_MS, (unsigned)g_http_count);
            }
            // Stop draining for this tick. The next tick will check the
            // backoff timer and retry if enough time has passed.
            return;
        }
    }
}

// ===========================================================================
// Process one receive event (called from the main loop)
// ===========================================================================
// Dispatch on the JSON "type" field if present:
//   - "CMD_RESULT"  -> handleControlResult() (control-plane)
//   - "CMD_ACK"     -> handleControlAck()    (control-plane)
//   - otherwise      -> telemetry packet (existing flow)
// Telemetry packets have no "type" field (they are the canonical reading
// schema); ACK and TIME_SYNC are not received by the gateway (those are
// sent FROM the gateway TO nodes, so they never arrive here).
void processRecv(const uint8_t src_mac[6], const uint8_t* data, int len) {
    // Gateway-to-gateway heartbeat is handled before node packet parsing.
    if (handleGatewayHeartbeat(src_mac, data, len)) return;

    // First try to parse as a CMD_RESULT (control-plane).
    {
        ControlResult r;
        if (parseControlResultFromJson(data, len, r)) {
            // Cross-check the source MAC matches the shop_id in the result.
            uint8_t mac_shop = shopIdFromMac(src_mac);
            if (mac_shop == 0 || mac_shop != r.shop_id) {
                Serial.printf("[GW][RX] CMD_RESULT source MAC mismatch (got shop %u, expected %u) -- ignored\n",
                              (unsigned)mac_shop, (unsigned)r.shop_id);
                return;
            }
            if (g_is_active) handleControlResult(r);
            else Serial.println(F("[GW][HA] passive gateway ignored CMD_RESULT"));
            return;
        }
    }
    // Try to parse as a CMD_ACK (control-plane).
    {
        char cid[COMMAND_ID_BUF_SIZE];
        uint8_t ack_shop;
        if (parseControlAckFromJson(data, len, cid, sizeof(cid), ack_shop)) {
            uint8_t mac_shop = shopIdFromMac(src_mac);
            if (mac_shop == 0 || mac_shop != ack_shop) {
                Serial.printf("[GW][RX] CMD_ACK source MAC mismatch (got shop %u, expected %u) -- ignored\n",
                              (unsigned)mac_shop, (unsigned)ack_shop);
                return;
            }
            if (g_is_active) handleControlAck(cid, ack_shop);
            else Serial.println(F("[GW][HA] passive gateway ignored CMD_ACK"));
            return;
        }
    }

    // Otherwise treat as a telemetry packet.
    SensorPacket pkt;
    if (!parsePacketFromJson(data, len, pkt)) {
        // Structural failure (JSON syntax error or missing mandatory field).
        // D-12: do NOT ACK. Log and drop.
        Serial.println(F("[GW][RX] structural failure: JSON parse failed or missing field -- no ACK"));
        return;
    }

    // Cross-reference the source MAC with the configured MAC table (D-09).
    uint8_t mac_shop = shopIdFromMac(src_mac);
    if (mac_shop == 0) {
        Serial.printf("[GW][RX] unknown source MAC %s -- packet rejected (no ACK)\n",
                      macToString(src_mac).c_str());
        return;
    }
    if (mac_shop != pkt.shop_id) {
        Serial.printf("[GW][RX] shop_id mismatch: source MAC belongs to shop %u, packet claims shop_id=%u -- rejected (no ACK)\n",
                      (unsigned)mac_shop, (unsigned)pkt.shop_id);
        return;
    }

    // Validate (structural + semantic) using the shared contract.
    ValidationResult v = validatePacket(pkt, NOMINAL_DC_VOLTAGE_V, POWER_CONSISTENCY_CHECK);

    ShopPeer* shop = shopById(pkt.shop_id);

    // Duplicate detection (only meaningful once the packet is at least
    // structurally valid). Hesham §9.4: a duplicate must NOT be reprocessed,
    // but the ACK must be re-sent.
    bool is_dup = false;
    if (v.structural_ok && shop) {
        is_dup = isDuplicate(shop, pkt.sequence_number);
    }

    if (!v.structural_ok) {
        // Structural failure (per D-12): no ACK, drop.
        Serial.printf("[GW][RX] structural reject shop=%u seq=%u reason=%s\n",
                      (unsigned)pkt.shop_id, (unsigned)pkt.sequence_number,
                      v.reason_string().c_str());
        return;
    }

    if (is_dup) {
        // A duplicate is still proof that this node is communicating.
        // Refresh liveness, but do not forward the reading a second time.
        // This also prevents a node from remaining OFFLINE when its earlier
        // ACK was lost and it retransmits an already-accepted sequence number.
        const uint32_t now_ms = millis();
        const bool was_online = shop->online;
        shop->last_valid_ms = now_ms;
        shop->online = true;

        // If the node had already timed out, report the recovery once.
        if (!was_online) {
            Serial.printf("[GW][STATUS] shop %u -> ONLINE (duplicate received)\n",
                          (unsigned)pkt.shop_id);
            if (g_is_active) enqueueStatus(pkt.shop_id, "ONLINE");
        }

        // ACK + log; do not enqueue for forwarding (Hesham §9.4).
        sendAck(src_mac, pkt.shop_id, pkt.sequence_number);
        Serial.printf("[GW][RX] DUPLICATE shop=%u seq=%u rssi=%d dBm -- ACK re-queued, not forwarded (the node did not see our earlier ACK)\n",
                      (unsigned)pkt.shop_id, (unsigned)pkt.sequence_number, (int)g_rx_rssi);
        return;
    }

    // Shop 1 may send null for MQ-135 until its first valid sample exists.
    // Treat ONLY this specific missing-MQ case as gateway-accepted even when
    // an older PacketContract copy still reports SEMANTIC_MQ135_PRESENCE.
    // All other semantic failures remain rejected under D-12.
    const bool mq135_pending =
        (pkt.shop_id == 1 && !pkt.has_mq135_raw_adc);
    const bool mq135_pending_only =
        mq135_pending &&
        (v.reason == ValidationReason::SEMANTIC_MQ135_PRESENCE);

    // Semantic failure (per D-12): ACK + log; do NOT forward to backend.
    if (!v.semantic_ok && !mq135_pending_only) {
        sendAck(src_mac, pkt.shop_id, pkt.sequence_number);
        Serial.printf("[GW][RX] SEMANTIC reject shop=%u seq=%u reason=%s -- ACK sent, not forwarded\n",
                      (unsigned)pkt.shop_id, (unsigned)pkt.sequence_number,
                      v.reason_string().c_str());
        return;
    }

    // Gateway-accepted packet (valid, or Shop 1 waiting for its first MQ-135
    // sample). Remember seq and update online state in either case so retries
    // are deduplicated and the shop is not incorrectly marked OFFLINE.
    rememberSeq(shop, pkt.sequence_number);
    uint32_t now_ms = millis();
    shop->last_valid_ms = now_ms;
    bool was_online = shop->online;
    shop->online = true;

    sendAck(src_mac, pkt.shop_id, pkt.sequence_number);
    Serial.printf("[GW][RX] %s rssi=%d dBm shop=%u seq=%u ts=%lu cust=%ld curr=%s pow=%s temp=%s hum=%s mq=%s fan=%s acs_raw=%s\n",
                  mq135_pending ? "ACCEPTED(MQ135_PENDING)" : "OK(valid,new)",
                  (int)g_rx_rssi,
                  (unsigned)pkt.shop_id, (unsigned)pkt.sequence_number,
                  (unsigned long)pkt.timestamp, (long)pkt.customers,
                  pkt.has_current_a ? String(pkt.current_a, 3).c_str() : "null",
                  pkt.has_power_w ? String(pkt.power_w, 3).c_str() : "null",
                  pkt.has_temperature_c ? String(pkt.temperature_c, 1).c_str() : "null",
                  pkt.has_humidity_pct ? String(pkt.humidity_pct, 1).c_str() : "null",
                  pkt.has_mq135_raw_adc ? String(pkt.mq135_raw_adc).c_str() : "null",
                  pkt.has_fan_level ? String((int)pkt.fan_level).c_str() : "null",
                  pkt.has_acs_raw_avg ? String(pkt.acs_raw_avg).c_str() : "null");

    const uint8_t shop_index = (uint8_t)(pkt.shop_id - 1);
    if (g_is_active) {
        // 2026-11-26 fix: forward EVERY accepted packet. A Shop 1 packet whose
        // MQ-135 is still null (warming up / no valid sample yet) is POSTed
        // with an explicit "mq135_raw_adc": null (see buildReadingJson); the
        // Backend validates null as sensor-unavailable and processes the rest
        // of the packet. The former skip-on-null branch is gone: an invalid
        // MQ-135 sample must never block the other sensor fields.
        enqueueReading(pkt);
    } else {
        // Preserve the latest sample per shop while PASSIVE (kept ONLY for
        // the failover bridge; nothing is POSTed while not ACTIVE). Every
        // accepted packet is forwardable now, so the latest packet — including
        // Shop 1 with a null MQ-135 — is what takeover flushes.
        g_standby_latest[shop_index] = pkt;
        g_standby_have_latest[shop_index] = true;
        Serial.printf("[GW][HA] passive cached shop=%u seq=%u forwardable=yes; not forwarded while PASSIVE\n",
                      (unsigned)pkt.shop_id, (unsigned)pkt.sequence_number);
    }

    // ONLINE transition event is forwarded only by the active gateway.
    if (!was_online) {
        Serial.printf("[GW][STATUS] shop %u -> ONLINE\n", (unsigned)pkt.shop_id);
        if (g_is_active) enqueueStatus(pkt.shop_id, "ONLINE");
    }
}

// ===========================================================================
// Offline detection (Hesham §10.1)
// ===========================================================================
void tickOffline(uint32_t now_ms) {
    for (uint8_t i = 0; i < 3; i++) {
        ShopPeer* shop = &g_shops[i];
        if (!shop->mac_set) continue;
        if (!shop->online) continue;
        // A packet may have been processed later in this loop than the `now`
        // snapshot captured at loop() entry. In that case unsigned subtraction
        // would underflow (e.g. 4294967294 ms) and mark the shop OFFLINE
        // immediately. Treat a future last_valid_ms as zero elapsed time.
        const uint32_t elapsed_ms = (uint32_t)(now_ms - shop->last_valid_ms);
        if ((int32_t)elapsed_ms < 0) continue;

        if (elapsed_ms >= OFFLINE_TIMEOUT_MS) {
            shop->online = false;
            Serial.printf("[GW][STATUS] shop %u -> OFFLINE (last valid %lu ms ago)\n",
                          (unsigned)(i + 1), (unsigned long)elapsed_ms);
            if (g_is_active) enqueueStatus((uint8_t)(i + 1), "OFFLINE");
        }
    }
}

// ===========================================================================
// Drain the receive ring (called from main loop)
// ===========================================================================
void drainRecvRing() {
    while (g_recv_tail != g_recv_head) {
        RecvEvent ev = g_recv_ring[g_recv_tail];
        g_recv_tail = (uint8_t)((g_recv_tail + 1) % RECV_RING_SIZE);
        if (!ev.used) continue;
        ev.used = false;
        g_rx_rssi = ev.rssi;
        processRecv(ev.src_mac, ev.data, ev.data_len);
    }
}

// ===========================================================================
// NTP for time() to back TIME_SYNC. We use pool.ntp.org as the default.
// If NTP fails, the gateway still broadcasts TIME_SYNC with epoch=0
// (documented "clock not synchronized" convention).
// ===========================================================================
void initNtp() {
    configTime(0, 0, "pool.ntp.org");
    Serial.println(F("[GW][NTP] configured; time() may take a few seconds to converge"));
}

// ===========================================================================
// CONTROL-PLANE: HTTP polling for pending commands + ESP-NOW dispatch +
// result reporting. (Master prompt §5, §6.)
// ===========================================================================
// (InflightCommand struct is declared early at the top of this file so the
// Arduino preprocessor can auto-generate prototypes for findInflight() and
// allocInflight().)

static InflightCommand g_inflight[GW_INFLIGHT_COMMANDS_MAX];

// Bounded ring of recently-dispatched command_ids (RAM-only). Prevents
// re-dispatching the same command if Flask returns a stale entry on the
// next poll (defensive; should not happen with a correctly-implemented
// backend that atomically transitions PENDING -> DISPATCHED).
struct GwDedupEntry {
    char id[COMMAND_ID_BUF_SIZE];
};
static GwDedupEntry g_gw_dedup[GW_COMMAND_DEDUP_WINDOW];
static uint8_t     g_gw_dedup_count = 0;
static uint8_t     g_gw_dedup_head  = 0;

bool gwIsDuplicateCommand(const char* command_id) {
    for (uint8_t i = 0; i < g_gw_dedup_count; i++) {
        if (strncmp(g_gw_dedup[i].id, command_id, COMMAND_ID_BUF_SIZE) == 0) return true;
    }
    return false;
}
void gwRememberCommand(const char* command_id) {
    strncpy(g_gw_dedup[g_gw_dedup_head].id, command_id, COMMAND_ID_BUF_SIZE - 1);
    g_gw_dedup[g_gw_dedup_head].id[COMMAND_ID_BUF_SIZE - 1] = '\0';
    g_gw_dedup_head = (uint8_t)((g_gw_dedup_head + 1) % GW_COMMAND_DEDUP_WINDOW);
    if (g_gw_dedup_count < GW_COMMAND_DEDUP_WINDOW) g_gw_dedup_count++;
}

// Find an in-flight slot by command_id, or null if not found.
InflightCommand* findInflight(const char* command_id) {
    for (uint8_t i = 0; i < GW_INFLIGHT_COMMANDS_MAX; i++) {
        if (g_inflight[i].active &&
            strncmp(g_inflight[i].cmd.command_id, command_id, COMMAND_ID_BUF_SIZE) == 0) {
            return &g_inflight[i];
        }
    }
    return nullptr;
}

// Allocate an in-flight slot, or null if all are full.
InflightCommand* allocInflight() {
    for (uint8_t i = 0; i < GW_INFLIGHT_COMMANDS_MAX; i++) {
        if (!g_inflight[i].active) return &g_inflight[i];
    }
    return nullptr;
}

// Build the JSON body for the result-reporting POST.
String buildControlResultJson(const ControlResult& r) {
    JsonDocument doc;
    doc["command_id"]        = r.command_id;
    doc["shop_id"]           = r.shop_id;
    doc["status"]            = r.status;
    if (r.applied_fan_level >= 0) {
        doc["applied_fan_level"] = (int)r.applied_fan_level;
    } else {
        doc["applied_fan_level"] = nullptr;
    }
    doc["error"]       = r.error;
    doc["executed_at"]  = (long)r.executed_at;
    String out;
    serializeJson(doc, out);
    return out;
}

// POST a CMD_RESULT to Flask. Uses its own HTTPClient (not the telemetry
// queue) -- control-plane results are reported promptly and never block the
// telemetry queue. If the POST fails transiently, the caller may retry.
HttpOutcome postControlResult(const ControlResult& r, int& out_code) {
    WiFiClient client;
    HTTPClient http;
    String url = String("http://") + LAPTOP_IP + ":" + FLASK_PORT + CONTROL_RESULT_ENDPOINT;
    if (!http.begin(client, url)) {
        out_code = -1;
        Serial.printf("[GW][CTRL][HTTP] begin failed: local_ip=%s target=%s\n",
                      WiFi.localIP().toString().c_str(), url.c_str());
        return HttpOutcome::TRANSIENT_FAILURE;
    }
    http.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
    http.setTimeout(HTTP_TIMEOUT_MS);
    http.addHeader(F("Content-Type"), F("application/json"));
    String body = buildControlResultJson(r);
    int code = http.POST(body);
    out_code = code;
    if (code > 0) {
        String resp = http.getString();
        (void)resp;
    } else {
        String detail = http.errorToString(code);
        Serial.printf("[GW][CTRL][HTTP][TRANSPORT] result POST failed code=%d (%s), WiFi=%d local_ip=%s target=%s\n",
                      code, detail.c_str(), (int)WiFi.status(),
                      WiFi.localIP().toString().c_str(), url.c_str());
    }
    http.end();
    if (code == 200 || code == 201) return HttpOutcome::SUCCESS;
    if (code >= 400 && code < 500) return HttpOutcome::PERMANENT_FAILURE;
    return HttpOutcome::TRANSIENT_FAILURE;
}

// Poll Flask for the next pending command. Returns true on success (even if
// no command is pending); false on transient HTTP failure (caller may retry
// at the next interval).
//
// On a successful poll that returns a command:
//   1. Validate the command structurally.
//   2. Check the gateway's own dedup ring -- skip if recently dispatched.
//   3. Check the target shop's online status; if OFFLINE, immediately POST a
//      FAILED result with error="NODE_OFFLINE".
//   4. Otherwise, allocate an in-flight slot, mark DISPATCHED, and send the
//      CMD packet to the target shop's MAC via ESP-NOW.
bool pollForNextCommand(uint32_t now_ms) {
    WiFiClient client;
    HTTPClient http;
    String url = String("http://") + LAPTOP_IP + ":" + FLASK_PORT + CONTROL_NEXT_ENDPOINT;
    if (!http.begin(client, url)) {
        Serial.printf("[GW][CTRL][POLL] http.begin failed: local_ip=%s target=%s\n",
                      WiFi.localIP().toString().c_str(), url.c_str());
        return false;
    }
    http.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
    http.setTimeout(CONTROL_POLL_TIMEOUT_MS);
    http.addHeader(F("Content-Type"), F("application/json"));
    // The polling body identifies this gateway. The Flask backend uses this
    // to atomically assign the next pending command to this gateway (so
    // multiple gateways could in principle share the load). For this
    // prototype, there is only one gateway.
    JsonDocument reqDoc;
    reqDoc["gateway_id"] = "gw-01";
    String reqBody;
    serializeJson(reqDoc, reqBody);
    int code = http.POST(reqBody);
    // MERGE FIX (2026-10-11, ported from Archive A, compile-verified):
    // a 204 response is the contractually defined idle state ("no pending
    // command"). Handle it BEFORE JSON deserialization. The baseline passed
    // the empty 204 body into deserializeJson, which failed the parse and
    // logged "[GW][CTRL][POLL] failed to parse response" on every idle poll
    // (log noise only, no functional impact). Early-return removes that.
    if (code == 204) {
        http.end();
        return true;
    }
    if (code != 200 && code != 201) {
        // Any other status is logged and retried at the next poll interval.
        String resp;
        if (code > 0) {
            resp = http.getString();
            Serial.printf("[GW][CTRL][POLL] HTTP status=%d response=%s (will retry next interval)\n",
                          code, resp.c_str());
        } else {
            String detail = http.errorToString(code);
            Serial.printf("[GW][CTRL][POLL] transport error code=%d (%s), WiFi=%d local_ip=%s target=%s (will retry next interval)\n",
                          code, detail.c_str(), (int)WiFi.status(),
                          WiFi.localIP().toString().c_str(), url.c_str());
        }
        http.end();
        return false;
    }
    String resp = http.getString();
    http.end();

    // Parse the response. Expected shape:
    //   {"command": {"command_id":"cmd-001","shop_id":1,"command_type":"SET_FAN_LEVEL","fan_level":2,"protocol_version":1,"issued_at":1762836420}}
    // or empty body / {"command": null} when no command is pending.
    JsonDocument respDoc;
    DeserializationError err = deserializeJson(respDoc, resp);
    if (err != DeserializationError::Ok) {
        Serial.println(F("[GW][CTRL][POLL] failed to parse response"));
        return false;
    }
    if (!respDoc.containsKey("command") || respDoc["command"].isNull()) {
        return true;   // no pending command
    }
    JsonObject c = respDoc["command"].as<JsonObject>();
    if (!c) return false;

    ControlCommand cmd = {};
    const char* cid = c["command_id"] | "";
    if (strlen(cid) == 0 || strlen(cid) > COMMAND_ID_MAX_LEN) {
        Serial.println(F("[GW][CTRL][POLL] bad command_id in response"));
        return false;
    }
    strncpy(cmd.command_id, cid, COMMAND_ID_BUF_SIZE - 1);
    cmd.shop_id          = (uint8_t)c["shop_id"]          | 0;
    const char* ct        = c["command_type"] | "";
    strncpy(cmd.command_type, ct, sizeof(cmd.command_type) - 1);
    // Do not cast before applying the fallback: the old expression
    //   (int8_t)c["fan_level"] | -1
    // always produced -1 because every value OR -1 is -1. Read and range-check
    // the JSON integer first, then narrow it to int8_t.
    const int requested_fan_level =
        c["fan_level"].is<int>() ? c["fan_level"].as<int>() : -1;
    cmd.fan_level = (requested_fan_level >= 0 && requested_fan_level <= 2)
                        ? (int8_t)requested_fan_level
                        : (int8_t)-1;
    cmd.protocol_version = (uint8_t)c["protocol_version"] | 0;
    cmd.issued_at         = (uint32_t)(c["issued_at"] | 0);

    // Validate the command.
    ControlValidationResult vr = validateControlCommand(cmd);
    if (!vr.ok) {
        // Build a FAILED result and post it back so Flask can move the
        // command out of PENDING. Use the same idempotency contract.
        ControlResult r = {};
        strncpy(r.command_id, cmd.command_id, COMMAND_ID_BUF_SIZE - 1);
        r.shop_id = cmd.shop_id;
        strncpy(r.status, CommandStatus::FAILED, sizeof(r.status) - 1);
        strncpy(r.error,  vr.reason_string().c_str(), sizeof(r.error) - 1);
        r.applied_fan_level = -1;
        r.executed_at = (uint32_t)time(nullptr);
        if (r.executed_at < 1700000000) r.executed_at = 0;
        Serial.printf("[GW][CTRL] REJECT invalid command %s: %s -- posting FAILED\n",
                      r.command_id, vr.reason_string().c_str());
        int pcode = 0;
        postControlResult(r, pcode);
        return true;
    }

    if (gwIsDuplicateCommand(cmd.command_id)) {
        Serial.printf("[GW][CTRL] DUPLICATE command_id=%s -- skipping dispatch\n",
                      cmd.command_id);
        return true;
    }

    // Target shop lookup
    ShopPeer* shop = shopById(cmd.shop_id);
    if (!shop || !shop->mac_set) {
        Serial.printf("[GW][CTRL] unknown shop %u -- posting FAILED\n", (unsigned)cmd.shop_id);
        ControlResult r = {};
        strncpy(r.command_id, cmd.command_id, COMMAND_ID_BUF_SIZE - 1);
        r.shop_id = cmd.shop_id;
        strncpy(r.status, CommandStatus::FAILED, sizeof(r.status) - 1);
        strncpy(r.error,  CommandError::WRONG_SHOP, sizeof(r.error) - 1);
        r.applied_fan_level = -1;
        r.executed_at = (uint32_t)time(nullptr);
        if (r.executed_at < 1700000000) r.executed_at = 0;
        int pcode = 0;
        postControlResult(r, pcode);
        return true;
    }
    if (!shop->online) {
        // Master prompt §6: do not falsely mark as executed.
        Serial.printf("[GW][CTRL] shop %u OFFLINE -- posting FAILED with NODE_OFFLINE\n",
                      (unsigned)cmd.shop_id);
        ControlResult r = {};
        strncpy(r.command_id, cmd.command_id, COMMAND_ID_BUF_SIZE - 1);
        r.shop_id = cmd.shop_id;
        strncpy(r.status, CommandStatus::FAILED, sizeof(r.status) - 1);
        strncpy(r.error,  "NODE_OFFLINE", sizeof(r.error) - 1);
        r.applied_fan_level = -1;
        r.executed_at = (uint32_t)time(nullptr);
        if (r.executed_at < 1700000000) r.executed_at = 0;
        int pcode = 0;
        postControlResult(r, pcode);
        return true;
    }

    InflightCommand* slot = allocInflight();
    if (!slot) {
        Serial.println(F("[GW][CTRL] no in-flight slot available -- will retry next poll"));
        return false;
    }
    slot->active           = true;
    slot->cmd              = cmd;
    slot->attempts         = 1;
    slot->cmd_ack_received = false;
    slot->dispatched_at_ms = now_ms;

    // Send the CMD packet via ESP-NOW to the target shop's MAC.
    String json = serializeControlCommandToJson(cmd);
    if (json.length() > ESPNOW_PAYLOAD_LIMIT_BYTES) {
        Serial.printf("[GW][CTRL] CMD too large (%u bytes) -- posting FAILED\n",
                      (unsigned)json.length());
        ControlResult r = {};
        strncpy(r.command_id, cmd.command_id, COMMAND_ID_BUF_SIZE - 1);
        r.shop_id = cmd.shop_id;
        strncpy(r.status, CommandStatus::FAILED, sizeof(r.status) - 1);
        strncpy(r.error,  "CMD_TOO_LARGE", sizeof(r.error) - 1);
        r.applied_fan_level = -1;
        r.executed_at = (uint32_t)time(nullptr);
        if (r.executed_at < 1700000000) r.executed_at = 0;
        slot->active = false;
        int pcode = 0;
        postControlResult(r, pcode);
        return true;
    }
    if (!gwQueueSend(shop->mac, (const uint8_t*)json.c_str(), json.length(),
                     GWTX_CMD, cmd.shop_id, 0, 0)) {
        // Queue saturation is a local dispatch failure, not a successful
        // dispatch. Free the in-flight slot and report a terminal error.
        slot->active = false;
        ControlResult r = {};
        strncpy(r.command_id, cmd.command_id, COMMAND_ID_BUF_SIZE - 1);
        r.shop_id = cmd.shop_id;
        strncpy(r.status, CommandStatus::FAILED, sizeof(r.status) - 1);
        strncpy(r.error, "GW_TX_QUEUE_FULL", sizeof(r.error) - 1);
        r.applied_fan_level = -1;
        r.executed_at = (uint32_t)time(nullptr);
        if (r.executed_at < 1700000000) r.executed_at = 0;
        int pcode = 0;
        postControlResult(r, pcode);
        Serial.printf("[GW][CTRL] dispatch queue full for command_id=%s -- reported FAILED\n",
                      cmd.command_id);
        return true;
    }

    // Only mark this command as seen after it has entered the TX queue.
    gwRememberCommand(cmd.command_id);
    Serial.printf("[GW][CTRL][DISPATCH] command_id=%s shop=%u type=%s fan=%d size=%u\n",
                  cmd.command_id, (unsigned)cmd.shop_id, cmd.command_type,
                  (int)cmd.fan_level, (unsigned)json.length());
    return true;
}

uint32_t g_last_control_poll_ms = 0;

void tickControlPoll(uint32_t now_ms) {
    if (!g_is_active) return;
    if (!wsnWifiIsConnected()) return;     // see tickHttpQueue()
    if ((now_ms - g_last_control_poll_ms) < CONTROL_POLL_INTERVAL_MS) return;
    g_last_control_poll_ms = now_ms;
    pollForNextCommand(now_ms);
}

// On receiving a CMD_RESULT from a node, look up the in-flight slot by
// command_id, mark it complete, and POST the result to Flask.
void handleControlResult(const ControlResult& r) {
    InflightCommand* slot = findInflight(r.command_id);
    if (slot) {
        Serial.printf("[GW][CTRL][RESULT] command_id=%s shop=%u status=%s applied=%d error=%s\n",
                      r.command_id, (unsigned)r.shop_id, r.status,
                      (int)r.applied_fan_level, r.error);
        slot->active = false;   // mark slot free for reuse
    } else {
        // Result for a command we don't have in flight. Could be a stale
        // retry from the node; forward to Flask anyway so the backend can
        // dedup.
        Serial.printf("[GW][CTRL][RESULT] orphan command_id=%s shop=%u -- forwarding anyway\n",
                      r.command_id, (unsigned)r.shop_id);
    }
    int pcode = 0;
    HttpOutcome oc = postControlResult(r, pcode);
    if (oc == HttpOutcome::SUCCESS) {
        Serial.printf("[GW][CTRL][HTTP][OK %d] result posted\n", pcode);
    } else {
        Serial.printf("[GW][CTRL][HTTP][%s %d] result post failed -- NOT retried (documented limitation)\n",
                      oc == HttpOutcome::PERMANENT_FAILURE ? "PERM" : "TRANS", pcode);
    }
}

// On receiving a CMD_ACK from a node (fast-ack of receipt), update the
// in-flight slot's state. We do NOT POST anything to Flask here -- the
// CMD_RESULT is the authoritative end-of-lifecycle event.
void handleControlAck(const char* command_id, uint8_t shop_id) {
    InflightCommand* slot = findInflight(command_id);
    if (slot && slot->cmd.shop_id == shop_id) {
        slot->cmd_ack_received = true;
        // Start a separate result window from the moment the node confirms
        // receipt. Do not re-dispatch an already-received command merely
        // because CMD_RESULT is still being transmitted/processed.
        slot->dispatched_at_ms = millis();
        Serial.printf("[GW][CTRL][ACK] command_id=%s shop=%u -- node acknowledged receipt; waiting for CMD_RESULT\n",
                      command_id, (unsigned)shop_id);
    } else {
        Serial.printf("[GW][CTRL][ACK] orphan/mismatched command_id=%s shop=%u -- ignoring\n",
                      command_id, (unsigned)shop_id);
    }
}

// Bounded retry on in-flight commands. If a CMD_RESULT has not arrived
// within CONTROL_DISPATCH_TIMEOUT_MS, retransmit the CMD packet (up to
// CONTROL_DISPATCH_MAX_RETRIES). On exhaustion, post a TIMEOUT result.
void tickInflight(uint32_t now_ms) {
    for (uint8_t i = 0; i < GW_INFLIGHT_COMMANDS_MAX; i++) {
        InflightCommand* slot = &g_inflight[i];
        if (!slot->active) continue;
        const uint32_t wait_ms = slot->cmd_ack_received
                                     ? CONTROL_RESULT_TIMEOUT_AFTER_ACK_MS
                                     : CONTROL_DISPATCH_TIMEOUT_MS;
        // Guard against a stale loop timestamp: HTTP polling earlier in the
        // same loop can dispatch a command using a newer millis() value than
        // the loop-entry snapshot. Unsigned subtraction would then wrap and
        // trigger an immediate retry/timeout.
        const int32_t elapsed_ms = (int32_t)(now_ms - slot->dispatched_at_ms);
        if (elapsed_ms < 0 || (uint32_t)elapsed_ms < wait_ms) continue;
        // Once CMD_ACK is received, the command is already at the node.
        // Do not dispatch it again: wait for CMD_RESULT, then report a
        // distinct timeout if the execution result never arrives.
        if (slot->cmd_ack_received ||
            slot->attempts >= (CONTROL_DISPATCH_MAX_RETRIES + 1)) {
            Serial.printf("[GW][CTRL][TIMEOUT] command_id=%s ack_received=%s -- posting TIMEOUT result\n",
                          slot->cmd.command_id, slot->cmd_ack_received ? "yes" : "no");
            ControlResult r = {};
            strncpy(r.command_id, slot->cmd.command_id, COMMAND_ID_BUF_SIZE - 1);
            r.shop_id = slot->cmd.shop_id;
            strncpy(r.status, CommandStatus::TIMEOUT, sizeof(r.status) - 1);
            strncpy(r.error, slot->cmd_ack_received
                                 ? "CMD_ACK_RECEIVED_NO_RESULT"
                                 : "NO_RESULT_FROM_NODE",
                    sizeof(r.error) - 1);
            r.applied_fan_level = -1;
            r.executed_at = (uint32_t)time(nullptr);
            if (r.executed_at < 1700000000) r.executed_at = 0;
            slot->active = false;
            int pcode = 0;
            postControlResult(r, pcode);
            continue;
        }
        // Retry
        ShopPeer* shop = shopById(slot->cmd.shop_id);
        if (!shop || !shop->mac_set) {
            slot->active = false;
            continue;
        }
        // If the shop went offline after we dispatched, give up immediately.
        if (!shop->online) {
            Serial.printf("[GW][CTRL][TIMEOUT] command_id=%s -- shop went offline, posting FAILED\n",
                          slot->cmd.command_id);
            ControlResult r = {};
            strncpy(r.command_id, slot->cmd.command_id, COMMAND_ID_BUF_SIZE - 1);
            r.shop_id = slot->cmd.shop_id;
            strncpy(r.status, CommandStatus::FAILED, sizeof(r.status) - 1);
            strncpy(r.error,  "NODE_OFFLINE", sizeof(r.error) - 1);
            r.applied_fan_level = -1;
            r.executed_at = (uint32_t)time(nullptr);
            if (r.executed_at < 1700000000) r.executed_at = 0;
            slot->active = false;
            int pcode = 0;
            postControlResult(r, pcode);
            continue;
        }

        String json = serializeControlCommandToJson(slot->cmd);
        if (!gwQueueSend(shop->mac, (const uint8_t*)json.c_str(), json.length(),
                         GWTX_CMD, slot->cmd.shop_id, 0, 0)) {
            // Do not consume a retry attempt when the local TX queue is full.
            // Re-check after one dispatch-timeout interval.
            slot->dispatched_at_ms = now_ms;
            Serial.printf("[GW][CTRL][RETRY] TX queue full for command_id=%s; retry deferred\n",
                          slot->cmd.command_id);
            continue;
        }

        slot->attempts++;
        slot->dispatched_at_ms = now_ms;
        Serial.printf("[GW][CTRL][DISPATCH][RETRY %u/%u] command_id=%s shop=%u\n",
                      (unsigned)slot->attempts,
                      (unsigned)(CONTROL_DISPATCH_MAX_RETRIES + 1),
                      slot->cmd.command_id, (unsigned)slot->cmd.shop_id);
    }
}

// ===========================================================================
// Arduino setup / loop
// ===========================================================================
void setup() {
    Serial.begin(SERIAL_BAUD_RATE);
    delay(200);
    Serial.println();
    Serial.println(F("================================================"));
    Serial.println(F("[GW] Central Gateway firmware booting"));
    Serial.println(F("[GW] Compiled against Arduino-ESP32 Core v3.x"));
    Serial.println(F("[GW] Build target: ESP32S3 Dev Module"));
    Serial.println(F("================================================"));

    g_is_active = false; // role election promotes primary after grace / standby after timeout

    Serial.printf("[GW][HA] configured GATEWAY_ID=%u, failover=%lu ms, heartbeat=%lu ms\n",
                  (unsigned)GATEWAY_ID, (unsigned long)GATEWAY_FAILOVER_TIMEOUT_MS,
                  (unsigned long)GATEWAY_HEARTBEAT_INTERVAL_MS);

    initShopPeers();

    if (!initWifiAndEspNow()) {
        // Repeat so the reason is visible even if the Serial Monitor was
        // opened after boot; scroll-back above has the exact cause.
        while (true) {
            Serial.println(F("[GW] FATAL: Wi-Fi/ESP-NOW/configuration init failed. Stopped. See [GW][CONFIG]/[MAC]/[ESPNOW] lines above, fix GatewayConfig.h/WifiSecrets.h and re-upload."));
            delay(5000);
        }
    }

    // Start failover timers only after Wi-Fi/ESP-NOW initialization, which can
    // block while associating with the access point.
    g_gateway_started_ms = millis();
    g_last_peer_heartbeat_ms = g_gateway_started_ms;
    g_last_heartbeat_sent_ms = g_gateway_started_ms - GATEWAY_HEARTBEAT_INTERVAL_MS;

    initNtp();
    // Send an initial TIME_SYNC to all peers (with epoch=0 if NTP has not
    // converged yet) and again every TIME_SYNC_INTERVAL_MS.
    g_last_time_sync_ms = millis();

    Serial.println(F("[GW] setup complete."));
    Serial.println(F("================================================"));
}

void loop() {
    uint32_t now = millis();

    // 0. Wi-Fi link maintenance (non-blocking) + redundancy role + peer heartbeat.
    wsnWifiTick("GW", now);
    tickGatewayRole(now);
    sendGatewayHeartbeat(now);
    tickPeerRadioStatus();
    tickHaStatus(now);

    // 1. Drain incoming ESP-NOW packets from the async ring.
    //    (Telemetry packets + CMD_RESULT + CMD_ACK are all routed here.)
    drainRecvRing();
    tickGwTx(now);          // ACKs / TIME_SYNC / CMD frames are released here (non-blocking)

    // 2. Offline detection.
    // Use a fresh timestamp because drainRecvRing() above may have updated
    // last_valid_ms after `now` was captured at the top of loop().
    tickOffline(millis());

    // 3. Periodic TIME_SYNC broadcast (every 60 s).
    if (g_is_active && (now - g_last_time_sync_ms) >= TIME_SYNC_INTERVAL_MS) {
        g_last_time_sync_ms = now;
        for (int i = 0; i < 3; i++) {
            if (g_shops[i].mac_set) sendTimeSync(g_shops[i].mac);
        }
    }

    // 4. HTTP forward queue (telemetry: bounded retry/backoff, non-blocking).
    //    Defect A fix: succeeds pop immediately and continue; only failures
    //    wait HTTP_RETRY_INTERVAL_MS.
    if (g_is_active) tickHttpQueue(now);
    // HTTP can block for up to HTTP_CONNECT_TIMEOUT_MS + HTTP_TIMEOUT_MS. Serve
    // radio traffic (and its ACKs) again before any further blocking stage.
    drainRecvRing();
    tickGwTx(millis());

    // 5. CONTROL-PLANE: poll Flask for pending commands (master prompt §5).
    //    Uses its OWN HTTPClient, never blocks the telemetry queue.
    tickControlPoll(millis());
    drainRecvRing();
    tickGwTx(millis());

    // 6. CONTROL-PLANE: bounded retry for in-flight commands (master prompt §6).
    //    If a CMD_RESULT has not arrived within CONTROL_DISPATCH_TIMEOUT_MS,
    //    retransmit the CMD packet (up to CONTROL_DISPATCH_MAX_RETRIES).
    //    On exhaustion, post a TIMEOUT result to Flask.
    if (g_is_active) tickInflight(millis());

    // Yield
    delay(1);
}
