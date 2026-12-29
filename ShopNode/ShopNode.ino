/*
 * ShopNode.ino  --  Smart Shops WSN shop-node firmware (shared by Shop 1, 2, 3).
 *
 * Authoritative spec: Mohamed Hesham, "WSN and Communication Design
 * Specification v2.0 (Corrected)", 10 October 2026.
 *
 * Implementer: Mohamed Alaa.
 *
 * HOW TO USE
 * ==========
 * 1. Edit NodeConfig.h:
 *    - Set SHOP_ID to 1, 2, or 3 for this physical board.
 *    - Set GATEWAY_MAC (Gateway 1) and BACKUP_GATEWAY_MAC (Gateway 2) to the
 *      real MACs read from each gateway's Serial Monitor at boot. Do NOT
 *      invent a MAC.
 *    - Copy WifiSecrets.h.example to WifiSecrets.h and enter the (hidden)
 *      SSID / password of the same network the gateways join.
 *    - Verify pin assignments and calibration constants.
 * 2. Select "ESP32S3 Dev Module" in Arduino IDE, install Arduino-ESP32
 *    Core v3.x (verified against v3.3.12), install Adafruit DHT sensor library and
 *    ArduinoJson (Benoit Blanchon). See docs/README_Arduino_IDE.md.
 * 3. Upload to the board. Open Serial Monitor at 115200 baud.
 *
 * The same sketch is uploaded three times, once per shop board, with
 * SHOP_ID set to 1, 2, and 3 respectively. Do NOT fork this sketch into
 * three divergent codebases. Shop 1 alone populates mq135_raw_adc.
 *
 * COMMUNICATION FLOW
 * ==================
 *   Sensors  ->  SensorReadings.h  ->  ShopNode builds SensorPacket
 *   ->  compact-JSON via ArduinoJson  ->  esp_now_send() to gateway MAC
 *   ->  wait up to NODE_ACK_TIMEOUT_MS (3 s) for the application-level ACK
 *   ->  on no ACK, retry up to NODE_ACK_MAX_RETRIES (3) times (same sequence_number)
 *   ->  telemetry cadence TX_INTERVAL_MS (20 s) is independent of the above
 *   ->  on ACK, mark delivered; on exhaustion, log and continue
 *
 *   Independently, the gateway sends TIME_SYNC (epoch seconds) on boot
 *   and every 60 s. The node stores (epoch_at_sync - millis_at_sync) and
 *   uses it to stamp every packet. Until sync, timestamp=0 is sent and
 *   the gateway accepts it (documented "clock not yet synchronized"
 *   convention per DECISION_LOG.md D-03).
 */

#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <ArduinoJson.h>
#include "NodeConfig.h"
#include "WsnMac.h"
#include "WifiRadio.h"
#include "PacketContract.h"
#include "SensorReadings.h"
#include "ControlContract.h"
#include "FanController.h"

// ===========================================================================
// Globals
// ===========================================================================
IRDirectionalCounter ir_counter(IR1_PIN, IR2_PIN,
                                 IR_DEBOUNCE_MS,
                                 IR_INCOMPLETE_TIMEOUT_MS,
                                 IR_SIMULTANEOUS_WINDOW_MS);
DHTSensorReader       dht_sensor(DHT_PIN, DHT_TYPE);
// ACS712-20A: fixed per-shop raw ADC zero baseline, 100 mV/A nominal
// sensitivity, divider correction, oversampling — see NodeConfig.h §8.
ACS712Reader           acs712(ACS712_PIN,
                              ACS712_VARIANT_SENSITIVITY_MV_PER_A,
                              ACS712_SAMPLES_PER_READING,
                              ACS712_SAMPLE_DELAY_MS,
                              ACS712_DIVIDER_RATIO);
#if SHOP_ID == 1
  MQ135Reader mq135(MQ135_PIN);
#endif

// Fan controller (master prompt §4). Constructed unconditionally; if
// FAN_INSTALLED is false, begin() will refuse to attach and applyLevel()
// will return -1 with a HARDWARE_NOT_READY error in the CMD_RESULT.
FanController fan(FAN_GATE_PIN,
                  FAN_DUTY_OFF, FAN_DUTY_MEDIUM, FAN_DUTY_HIGH,
                  FAN_PWM_FREQ_HZ, FAN_PWM_RESOLUTION_BITS,
                  FAN_MEDIUM_STARTUP_BOOST_ENABLED,
                  FAN_MEDIUM_STARTUP_BOOST_DUTY,
                  FAN_MEDIUM_STARTUP_BOOST_MS);

// Fan actuation is command-only: the node never derives a fan level from
// customer count, temperature, or air-quality readings. It reports sensor
// telemetry and applies an explicit SET_FAN_LEVEL command received from the
// gateway. FanController::begin() initializes the output to OFF as a safe
// boot state; this is initialization, not an automatic control policy.

// ESP-NOW peers: preferred primary and backup gateway.
uint8_t gateway_peer[6] = {0,0,0,0,0,0};
uint8_t backup_gateway_peer[6] = {0,0,0,0,0,0};
uint8_t g_node_mac[6]    = {0,0,0,0,0,0};   // this node's real STA MAC (validated)
bool    g_backup_configured = false;        // false => PRIMARY-ONLY diagnostic mode

// Radio-level (MAC-layer) result of the most recent send to each gateway,
// updated by the ESP-NOW send callback. 0 = no result yet, 1 = OK, 2 = FAIL.
//
// FOUR DISTINCT STAGES (never conflate them):
//   1. radio send callback  : the PEER'S RADIO acknowledged the frame (MAC level)
//   2. gateway reception    : the gateway firmware saw the frame   ([GW][RX])
//   3. gateway validation   : MAC<->shop_id, structure, dedup      ([GW][RX])
//   4. application ACK      : JSON {"type":"ACK",...} received here ([NODE][ACK])
// Only stage 4 proves the packet was accepted.
volatile uint8_t g_radio_last[2]   = {0, 0};   // [0]=G1 (primary), [1]=G2 (backup)
volatile uint8_t g_radio_logged[2] = {0, 0};   // last state already printed
volatile uint32_t g_radio_ok_count[2]   = {0, 0};
volatile uint32_t g_radio_fail_count[2] = {0, 0};
volatile uint8_t g_attempt_radio[2]     = {0, 0};   // radio result of the CURRENT attempt only
uint32_t g_delivered_count = 0;
uint32_t g_gaveup_count    = 0;

// Sequence number: uint16 starting at 1 (D-06). 0 is reserved as "no packet yet".
uint16_t g_sequence = PACKET_SEQ_START;

// Pending-packet state for the retry loop.
struct PendingPacket {
    bool        active       = false;
    SensorPacket packet;
    uint32_t    sent_at_ms  = 0;
    uint32_t    first_sent_ms = 0;   // time of attempt 1 (for delivery-latency logging)
    uint8_t     attempts    = 0;   // 1 initial + up to 3 retries = 4 total
};
PendingPacket g_pending;

// Last-sensor snapshot (latest sensor reading, refreshed at sensor rate).
float g_last_temp_c     = 0.0f;   bool g_have_temp   = false;
float g_last_hum_pct    = 0.0f;   bool g_have_hum    = false;
float g_last_current_a  = 0.0f;   bool g_have_current = false;
int32_t g_last_mq135    = 0;       bool g_have_mq135  = false;

// Time sync (D-03): gateway pushes TIME_SYNC at boot and every 60 s.
bool     g_time_synced      = false;
uint32_t g_epoch_at_sync    = 0;
uint32_t g_millis_at_sync    = 0;
uint32_t g_last_time_sync_req_ms = 0;

// Next transmission time (TX_INTERVAL_MS, with optional stagger).
uint32_t g_next_tx_ms = 0;

// ===========================================================================
// CONTROL-PLANE STATE (master prompt §4 and §6)
// ===========================================================================
// Bounded ring of recently-executed command_ids (RAM-only). Prevents
// duplicate CMD packets (e.g., from gateway retries after a lost
// CMD_RESULT) from re-applying the same fan action. Lost on reboot
// (documented limitation in DECISION_LOG.md).
struct DedupEntry {
    char id[COMMAND_ID_BUF_SIZE];
};
static DedupEntry g_cmd_dedup[NODE_COMMAND_DEDUP_WINDOW];
static uint8_t   g_cmd_dedup_count = 0;
static uint8_t   g_cmd_dedup_head  = 0;

bool isDuplicateCommand(const char* command_id) {
    for (uint8_t i = 0; i < g_cmd_dedup_count; i++) {
        if (strncmp(g_cmd_dedup[i].id, command_id, COMMAND_ID_BUF_SIZE) == 0) {
            return true;
        }
    }
    return false;
}
void rememberCommand(const char* command_id) {
    strncpy(g_cmd_dedup[g_cmd_dedup_head].id, command_id, COMMAND_ID_BUF_SIZE - 1);
    g_cmd_dedup[g_cmd_dedup_head].id[COMMAND_ID_BUF_SIZE - 1] = '\0';
    g_cmd_dedup_head = (uint8_t)((g_cmd_dedup_head + 1) % NODE_COMMAND_DEDUP_WINDOW);
    if (g_cmd_dedup_count < NODE_COMMAND_DEDUP_WINDOW) g_cmd_dedup_count++;
}

// Pending CMD_RESULT to send back to the gateway. Only one in flight at a
// time (we apply commands synchronously in the main loop and queue the
// result immediately). If the gateway's radio is unavailable, we retry
// sending this result up to a bounded number of times.
struct PendingResult {
    bool           active = false;
    ControlResult  result;
    uint8_t        attempts = 0;
    uint32_t       sent_at_ms = 0;
};
PendingResult g_pending_result;

// Async ring of incoming CMD packets (so the ESP-NOW recv callback never
// blocks on apply-level or fan-PWM work).
struct CmdEvent {
    bool            used;
    ControlCommand  cmd;
};
#define CMD_RING_SIZE  4
static CmdEvent g_cmd_ring[CMD_RING_SIZE];
static volatile uint8_t g_cmd_head = 0;
static volatile uint8_t g_cmd_tail = 0;

// Compute a current Unix-seconds timestamp (or 0 if unsynced).
uint32_t currentTimestamp(uint32_t now_ms) {
    if (!g_time_synced) return 0;
    return (uint32_t)(g_epoch_at_sync + (now_ms - g_millis_at_sync) / 1000UL);
}

// ===========================================================================
// MAC helpers
// ===========================================================================
String macToString(const uint8_t m[6]) {
    char buf[18];
    wsnMacFormat(m, buf, sizeof(buf));
    return String(buf);
}

// ===========================================================================
// ESP-NOW callbacks
// ===========================================================================
// Arduino-ESP32 Core 3.x send-callback signature.
// Per the installed Core v3.x (verified against v3.3.12), the typedef is:
//   typedef void (*esp_now_send_cb_t)(
//       const esp_now_send_info_t* tx_info, esp_now_send_status_t status);
// where esp_now_send_info_t is a typedef for wifi_tx_info_t, which has a
// `des_addr` field (destination MAC, verified in ESP-IDF v5.5.1
// esp_wifi_types_generic.h). We use it to attribute the radio result to G1/G2.
// ---------------------------------------------------------------------------
// Serialized radio TX queue.
// ESP-NOW frames to G1 and G2 are sent ONE AT A TIME (next frame is released
// only after the previous send callback, or a timeout), G1 first, and the G2
// copy is delayed by NODE_BACKUP_SEND_DELAY_MS so G1's application ACK is not
// received while this node's radio is busy retransmitting to an unreachable G2.
// ---------------------------------------------------------------------------
#define NODE_TXQ_SIZE 4
struct NodeTxFrame {
    bool     used;
    bool     need[2];                 // still to be sent to [0]=G1 / [1]=G2
    uint32_t due_ms[2];
    uint16_t len;
    uint32_t order;
    uint8_t  data[ESPNOW_PAYLOAD_LIMIT_BYTES];
};
static NodeTxFrame      g_txq[NODE_TXQ_SIZE];
static uint32_t         g_tx_order = 0;
static volatile bool    g_tx_inflight = false;
static volatile int8_t  g_tx_inflight_idx = -1;      // 0=G1 1=G2
static int8_t           g_tx_inflight_frame = -1;
static uint32_t         g_tx_inflight_since = 0;

// Arduino-ESP32 Core 3.x send-callback signature (verified in the source
// comments against v3.3.12; NOT compiled by the author of this change):
//   typedef void (*esp_now_send_cb_t)(const esp_now_send_info_t*, esp_now_send_status_t);
// tx_info->des_addr is the destination MAC; it attributes the result to G1/G2.
void onEspNowSent(const esp_now_send_info_t* tx_info, esp_now_send_status_t status) {
    // Radio-level result ONLY (stage 1). Not an application ACK.
    if (!tx_info || !tx_info->des_addr) return;
    int idx = -1;
    if (memcmp(tx_info->des_addr, gateway_peer, 6) == 0) idx = 0;
    else if (g_backup_configured && memcmp(tx_info->des_addr, backup_gateway_peer, 6) == 0) idx = 1;
    if (idx < 0) return;
    bool ok = (status == ESP_NOW_SEND_SUCCESS);
    if (ok) { g_radio_last[idx] = 1; g_radio_ok_count[idx]++; }
    else    { g_radio_last[idx] = 2; g_radio_fail_count[idx]++; }
    g_attempt_radio[idx] = ok ? 1 : 2;
    if (g_tx_inflight && g_tx_inflight_idx == idx) g_tx_inflight = false;   // release next frame
}

const char* radioStateText(uint8_t st) {
    return st == 1 ? "OK" : (st == 2 ? "FAIL" : "none");
}

bool nodeTxBusy() {
    if (g_tx_inflight) return true;
    for (uint8_t i = 0; i < NODE_TXQ_SIZE; i++) if (g_txq[i].used) return true;
    return false;
}

// Copy a frame into the TX queue (G1 now, G2 after NODE_BACKUP_SEND_DELAY_MS).
bool queueFrame(const uint8_t* data, size_t len, uint32_t now_ms) {
    if (!data || len == 0 || len > ESPNOW_PAYLOAD_LIMIT_BYTES) return false;
    for (uint8_t i = 0; i < NODE_TXQ_SIZE; i++) {
        if (g_txq[i].used) continue;
        NodeTxFrame& f = g_txq[i];
        memcpy(f.data, data, len);
        f.len        = (uint16_t)len;
        f.need[0]    = true;
        f.due_ms[0]  = now_ms;
        f.need[1]    = g_backup_configured;
        f.due_ms[1]  = now_ms + NODE_BACKUP_SEND_DELAY_MS;
        f.order      = ++g_tx_order;
        f.used       = true;
        return true;
    }
    Serial.println(F("[NODE][RADIO] TX queue full -- frame dropped (will be retried by the ACK timeout logic if it was telemetry)"));
    return false;
}

// Call every loop iteration. Never blocks.
void tickNodeTx(uint32_t now_ms) {
    if (g_tx_inflight) {
        if ((uint32_t)(now_ms - g_tx_inflight_since) < NODE_RADIO_SEND_TIMEOUT_MS) return;
        Serial.printf("[NODE][RADIO] no send-callback from G%d within %lu ms -- releasing queue\n",
                      (int)g_tx_inflight_idx + 1, (unsigned long)NODE_RADIO_SEND_TIMEOUT_MS);
        g_tx_inflight = false;
    }
    // Release finished frames (only once their data is no longer in flight).
    for (uint8_t i = 0; i < NODE_TXQ_SIZE; i++) {
        if (g_txq[i].used && !g_txq[i].need[0] && !g_txq[i].need[1]) g_txq[i].used = false;
    }
    int bi = -1, bd = -1;
    for (uint8_t i = 0; i < NODE_TXQ_SIZE; i++) {
        if (!g_txq[i].used) continue;
        for (uint8_t d = 0; d < 2; d++) {
            if (!g_txq[i].need[d]) continue;
            if ((int32_t)(now_ms - g_txq[i].due_ms[d]) < 0) continue;
            if (bi < 0 || g_txq[i].order < g_txq[bi].order) { bi = i; bd = d; }
            break;   // within one frame, G1 (d=0) always precedes G2
        }
    }
    if (bi < 0) return;
    NodeTxFrame& f = g_txq[bi];
    const uint8_t* dest = (bd == 0) ? gateway_peer : backup_gateway_peer;
    f.need[bd] = false;
    g_tx_inflight_idx   = (int8_t)bd;
    g_tx_inflight_frame = (int8_t)bi;
    g_tx_inflight_since = now_ms;
    g_tx_inflight       = true;                       // set BEFORE sending: callback may fire immediately
    esp_err_t e = esp_now_send(dest, f.data, f.len);
    if (e != ESP_OK) {
        g_tx_inflight = false;
        g_attempt_radio[bd] = 2;
        Serial.printf("[NODE][RADIO] esp_now_send to G%d rejected err=%d (0x%X)%s\n", bd + 1, (int)e, (unsigned)e,
                      (e == ESP_ERR_ESPNOW_NOT_FOUND) ? " -- peer not registered" :
                      (e == ESP_ERR_ESPNOW_IF)        ? " -- wrong Wi-Fi interface" : "");
    }
}

// ---------------------------------------------------------------------------
// Receive path. The callback only COPIES the frame into a small ring; all JSON
// parsing and decisions happen in the main loop (drainNodeRx), so the Wi-Fi
// task is never held up and ACKs cannot overwrite each other.
// Core 3.x recv signature: void cb(const esp_now_recv_info_t*, const uint8_t*, int)
// ---------------------------------------------------------------------------
struct NodeRxEvent {
    uint8_t  from_gw;      // 1 = G1, 2 = G2
    int8_t   rssi;
    uint16_t len;
    uint8_t  data[ESPNOW_PAYLOAD_LIMIT_BYTES + 1];
};
#define NODE_RX_RING 6
static NodeRxEvent        g_rx_ring[NODE_RX_RING];
static volatile uint8_t   g_rx_head = 0;     // written by the callback only
static volatile uint8_t   g_rx_tail = 0;     // written by the main loop only
static volatile uint32_t  g_rx_dropped = 0;

volatile bool      g_time_sync_flag     = false;
volatile uint32_t  g_time_sync_epoch    = 0;

void onEspNowRecv(const esp_now_recv_info_t* recv_info, const uint8_t* data, int len) {
    if (!recv_info || !data || len <= 0 || len > (int)ESPNOW_PAYLOAD_LIMIT_BYTES) return;
    // Only the two configured gateways may talk to this node (ACK, TIME_SYNC
    // and fan CMD all originate from a gateway). Anything else is ignored.
    uint8_t from_gw = 0;
    if (recv_info->src_addr) {
        if (memcmp(recv_info->src_addr, gateway_peer, 6) == 0) from_gw = 1;
        else if (g_backup_configured && memcmp(recv_info->src_addr, backup_gateway_peer, 6) == 0) from_gw = 2;
    }
    if (from_gw == 0) return;
    uint8_t head = g_rx_head;
    uint8_t next = (uint8_t)((head + 1) % NODE_RX_RING);
    if (next == g_rx_tail) { g_rx_dropped++; return; }        // ring full: drop newest
    NodeRxEvent& ev = g_rx_ring[head];
    ev.from_gw = from_gw;
    ev.rssi    = recv_info->rx_ctrl ? (int8_t)recv_info->rx_ctrl->rssi : 0;
    ev.len     = (uint16_t)len;
    memcpy(ev.data, data, len);
    ev.data[len] = 0;
    g_rx_head = next;
}

// ===========================================================================
// Wi-Fi + ESP-NOW init
// ===========================================================================
bool initWifiForEspNow() {
    Serial.println(F("[NODE][WIFI] bringing up STA mode for ESP-NOW"));
    wsnWifiInit("NODE");

    // Real station MAC -- read AFTER the Wi-Fi driver is started, validated.
    if (!wsnReadStaMac(g_node_mac, "NODE")) {
        Serial.println(F("[NODE][MAC] FATAL: no valid station MAC. Cannot run ESP-NOW."));
        return false;
    }
    Serial.printf("[NODE][MAC] this node's MAC = %s\n", macToString(g_node_mac).c_str());

    // Associate with the (hidden) AP so the radio lands on the AP's channel
    // (Hesham §13.1, D-17). If that fails the radio is pinned to an explicit
    // fallback channel and the failure is reported -- never silently ignored.
    bool associated = wsnWifiConnectBlocking("NODE", WIFI_CONNECT_TIMEOUT_MS);
    wsnSettleRadioChannel("NODE", associated);
    return true;
}

bool addEspNowPeer(const uint8_t mac[6], const char* label) {
    esp_now_peer_info_t peer = {};
    memcpy(peer.peer_addr, mac, 6);
    peer.channel = 0;              // 0 = follow the current Wi-Fi channel
    peer.ifidx   = WIFI_IF_STA;    // peers are reached through the STA interface
    peer.encrypt = false;          // unencrypted on BOTH sides (gateway uses encrypt=false too)
    esp_err_t e = esp_now_add_peer(&peer);
    if (e == ESP_OK || e == ESP_ERR_ESPNOW_EXIST) return true;
    Serial.printf("[NODE][ESPNOW] esp_now_add_peer(%s) FAILED err=%d (0x%X)\n", label, (int)e, (unsigned)e);
    return false;
}

// Validate configuration, then bring up ESP-NOW. Every failure prints the
// exact reason.
bool initEspNow() {
    // ---- primary gateway (mandatory) ----
    WsnMacStatus ps = wsnParseMac(GATEWAY_MAC, gateway_peer);
    if (ps != WSN_MAC_OK) {
        Serial.printf("[NODE][CONFIG] GATEWAY_MAC (G1) invalid: %s\n", wsnMacStatusText(ps));
        Serial.println(F("[NODE][CONFIG]   -> set GATEWAY_MAC in NodeConfig.h to Gateway 1's MAC from its Serial Monitor."));
        return false;
    }
    // ---- backup gateway ----
    WsnMacStatus bs = wsnParseMac(BACKUP_GATEWAY_MAC, backup_gateway_peer);
    if (bs == WSN_MAC_OK) {
        g_backup_configured = true;
    } else if (bs == WSN_MAC_PLACEHOLDER_ZERO && ALLOW_PRIMARY_ONLY_MODE) {
        g_backup_configured = false;
        memset(backup_gateway_peer, 0, 6);
        Serial.println(F("[NODE][CONFIG] BACKUP_GATEWAY_MAC (G2) is the 00:00:00:00:00:00 placeholder."));
        Serial.println(F("[NODE][CONFIG] *** PRIMARY-ONLY MODE -- FAILOVER NOT OPERATIONAL (diagnostic use only) ***"));
        Serial.println(F("[NODE][CONFIG]   -> enter Gateway 2's real MAC in BACKUP_GATEWAY_MAC (NodeConfig.h) to enable redundancy."));
    } else {
        Serial.printf("[NODE][CONFIG] BACKUP_GATEWAY_MAC (G2) invalid: %s\n", wsnMacStatusText(bs));
        if (bs == WSN_MAC_PLACEHOLDER_ZERO) {
            Serial.println(F("[NODE][CONFIG]   ALLOW_PRIMARY_ONLY_MODE is false -> G2 MAC is mandatory."));
        }
        Serial.println(F("[NODE][CONFIG]   -> set BACKUP_GATEWAY_MAC in NodeConfig.h to Gateway 2's MAC from its Serial Monitor."));
        return false;
    }
    if (g_backup_configured && memcmp(gateway_peer, backup_gateway_peer, 6) == 0) {
        Serial.println(F("[NODE][CONFIG] Primary and backup gateway MACs must be different"));
        return false;
    }
    if (memcmp(gateway_peer, g_node_mac, 6) == 0 ||
        (g_backup_configured && memcmp(backup_gateway_peer, g_node_mac, 6) == 0)) {
        Serial.println(F("[NODE][CONFIG] a gateway MAC equals THIS node's MAC -- wrong value entered (a node MAC was pasted as a gateway MAC?)"));
        return false;
    }

    esp_err_t ie = esp_now_init();
    if (ie != ESP_OK) {
        Serial.printf("[NODE][ESPNOW] esp_now_init() failed err=%d (0x%X)\n", (int)ie, (unsigned)ie);
        return false;
    }
    esp_now_register_send_cb(onEspNowSent);
    esp_now_register_recv_cb(onEspNowRecv);

    if (!addEspNowPeer(gateway_peer, "G1")) return false;
    Serial.printf("[NODE][ESPNOW] primary peer (G1) registered: %s\n", macToString(gateway_peer).c_str());
    if (g_backup_configured) {
        if (!addEspNowPeer(backup_gateway_peer, "G2")) return false;
        Serial.printf("[NODE][ESPNOW] backup peer (G2) registered: %s\n", macToString(backup_gateway_peer).c_str());
    } else {
        Serial.println(F("[NODE][ESPNOW] backup peer (G2) NOT registered (primary-only mode)"));
    }
    Serial.printf("[NODE][ESPNOW] ready on channel %d (%s)\n", wsnCurrentChannel(),
                  wsnWifiIsConnected() ? "AP channel" : "FALLBACK channel -- NOT associated");
    return true;
}

// ===========================================================================
// Packet build
// ===========================================================================
void buildPacket(SensorPacket& p, uint32_t now_ms) {
    p.shop_id          = SHOP_ID;
    p.sequence_number  = g_sequence;             // current packet's seq#
    // Timestamp (D-03): use synced epoch if available; else 0.
    if (g_time_synced) {
        p.timestamp = (uint32_t)(g_epoch_at_sync + (now_ms - g_millis_at_sync) / 1000UL);
    } else {
        p.timestamp = TIMESTAMP_UNSIGNALED_VALUE;   // 0 = clock not yet synced
    }
    p.customers       = ir_counter.count();
    if (p.customers < 0) p.customers = 0;          // hard-clamp to be safe

    // Smart Logic integration (2026-10-21, §6.3): cumulative confirmed IR
    // counters, carried end to end to the Smart Logic engine.
    p.has_people_in_total  = true;
    p.people_in_total      = ir_counter.inTotal();
    p.has_people_out_total = true;
    p.people_out_total     = ir_counter.outTotal();

    // DHT11/DHT sensor (selected by DHT_TYPE in NodeConfig.h)
    p.has_temperature_c = g_have_temp;
    p.temperature_c    = g_last_temp_c;
    p.has_humidity_pct = g_have_hum;
    p.humidity_pct     = g_last_hum_pct;

    // ACS712
    p.has_current_a    = g_have_current;
    p.current_a        = g_last_current_a;

    // Carry one compact raw-ADC diagnostic value inside the SAME telemetry
    // packet. No extra ESP-NOW frame, ACK, queue slot, or backend field.
    p.has_acs_raw_avg = acs712.diagnostic_available();
    if (p.has_acs_raw_avg) {
        const float raw = acs712.last_raw_average();
        p.acs_raw_avg = (uint16_t)constrain((int)(raw + 0.5f), 0, 4095);
    }

    // Power: only when current is available AND nominal voltage is configured.
    if (g_have_current && NOMINAL_DC_VOLTAGE_V > 0.0f) {
        p.has_power_w  = true;
        p.power_w      = NOMINAL_DC_VOLTAGE_V * g_last_current_a;
    } else {
        p.has_power_w  = false;       // null
    }

    // MQ-135 (Shop 1 only)
#if SHOP_ID == 1
    p.has_mq135_raw_adc = g_have_mq135;
    p.mq135_raw_adc    = g_last_mq135;
#else
    p.has_mq135_raw_adc = false;      // null on Shops 2, 3
#endif

    // Fan level: report the most recently applied fan state (master prompt §4).
    // Distinguish requested (in CMD) from confirmed (applied) — we report the
    // APPLIED level here. The requested level was never stored separately on
    // the node; if needed, it can be added to the CMD_RESULT packet.
    // If FAN_INSTALLED is false or applyLevel() has never succeeded, fan_level
    // is null in the telemetry packet.
    if (FAN_INSTALLED && fan.appliedLevel() >= 0) {
        p.has_fan_level = true;
        p.fan_level    = fan.appliedLevel();
    } else {
        p.has_fan_level = false;       // null -- no fan or not yet applied
    }
}

// Serialize telemetry with the optional raw-ADC diagnostic. If a rare worst-case
// payload (e.g. both uint32 counters at their maximum plus long float values)
// would exceed the ESP-NOW limit, drop ONLY the diagnostic field and preserve
// the normal telemetry packet.
String serializeNodePacketForTx(SensorPacket& packet) {
    String json = serializePacketToJson(packet);
    if (json.length() > ESPNOW_PAYLOAD_LIMIT_BYTES && packet.has_acs_raw_avg) {
        packet.has_acs_raw_avg = false;
        json = serializePacketToJson(packet);
    }
    return json;
}

// ===========================================================================
// Transmission + retry loop (non-blocking)
// ===========================================================================
// Sequence-number increment with wrap (D-06 start-at-1, D-07 wrap to 1).
// Returns the NEXT sequence number to use after `cur` was used.
static inline uint16_t nextSeq(uint16_t cur) {
    if (cur >= PACKET_SEQ_MAX_UINT16) return PACKET_SEQ_START;  // 65535 -> 1
    return (uint16_t)(cur + 1);
}

void startTransmit(uint32_t now_ms) {
    // Defect E (sequence-number correctness):
    // The previous version did `g_sequence++` BEFORE buildPacket, which made
    // the first transmitted packet use seq=2 (since g_sequence starts at 1).
    // Fix: use the CURRENT g_sequence for this packet, then advance to the
    // next value AFTER the build. The first packet now correctly uses seq=1.
    uint16_t this_seq = g_sequence;

    buildPacket(g_pending.packet, now_ms);
    // buildPacket() uses g_sequence internally; ensure it matches this_seq.
    g_pending.packet.sequence_number = this_seq;
    g_pending.active     = true;
    g_pending.sent_at_ms = now_ms;
    g_pending.first_sent_ms = now_ms;
    g_pending.attempts   = 1;     // initial attempt

    // Advance g_sequence for the NEXT packet (after this attempt is queued).
    g_sequence = nextSeq(this_seq);

    String json = serializeNodePacketForTx(g_pending.packet);

    if (json.length() > ESPNOW_PAYLOAD_LIMIT_BYTES) {
        Serial.printf("[NODE][TX] PACKET TOO LARGE: %u bytes (limit %u) -- not sent\n",
                      (unsigned)json.length(), (unsigned)ESPNOW_PAYLOAD_LIMIT_BYTES);
        g_pending.active = false;
        return;
    }
    g_attempt_radio[0] = 0; g_attempt_radio[1] = 0;
    if (!queueFrame((const uint8_t*)json.c_str(), json.length(), now_ms)) {
        Serial.println(F("[NODE][TX] could not queue frame; the ACK-timeout logic will retry"));
    }

    Serial.printf("[NODE][TX] queued attempt 1/%u shop=%u seq=%u ack_timeout=%lu ms ts=%lu cust=%ld curr=%.3f pow=%s temp=%.1f hum=%.1f mq=%s fan=%s size=%u\n",
                  (unsigned)(NODE_ACK_MAX_RETRIES + 1),
                  (unsigned)g_pending.packet.shop_id,
                  (unsigned)g_pending.packet.sequence_number,
                  (unsigned long)NODE_ACK_TIMEOUT_MS,
                  (unsigned long)g_pending.packet.timestamp,
                  (long)g_pending.packet.customers,
                  g_pending.packet.has_current_a ? g_pending.packet.current_a : -1.0f,
                  g_pending.packet.has_power_w ? String(g_pending.packet.power_w, 3).c_str() : "null",
                  g_pending.packet.has_temperature_c ? g_pending.packet.temperature_c : -99.0f,
                  g_pending.packet.has_humidity_pct ? g_pending.packet.humidity_pct : -99.0f,
                  g_pending.packet.has_mq135_raw_adc ? String(g_pending.packet.mq135_raw_adc).c_str() : "null",
                  g_pending.packet.has_fan_level ? String((int)g_pending.packet.fan_level).c_str() : "null",
                  (unsigned)json.length());
}

void retryTransmit(uint32_t now_ms) {
    if (!g_pending.active) return;
    g_pending.attempts++;
    g_pending.sent_at_ms = now_ms;
    g_attempt_radio[0] = 0; g_attempt_radio[1] = 0;
    // SAME packet, SAME sequence_number: the gateway deduplicates and re-ACKs.
    String json = serializeNodePacketForTx(g_pending.packet);
    bool queued = queueFrame((const uint8_t*)json.c_str(), json.length(), now_ms);
    Serial.printf("[NODE][TX][RETRY %u/%u] shop=%u seq=%u ack_timeout=%lu ms queued=%s\n",
                  (unsigned)(g_pending.attempts - 1),
                  (unsigned)NODE_ACK_MAX_RETRIES,
                  (unsigned)g_pending.packet.shop_id,
                  (unsigned)g_pending.packet.sequence_number,
                  (unsigned long)NODE_ACK_TIMEOUT_MS,
                  queued ? "yes" : "NO(queue full)");
}

// Stage 4: an application-level ACK arrived (parsed in the main loop).
// It acknowledges the pending packet ONLY if BOTH shop_id and sequence_number
// match. A late ACK for an earlier packet can therefore never acknowledge a
// newer one.
void handleAck(uint8_t from_gw, uint8_t sid, uint16_t seq, int8_t rssi, uint32_t now_ms) {
    if (sid != SHOP_ID) {
        Serial.printf("[NODE][ACK] ignored ACK for other shop=%u seq=%u (we are shop %u)\n",
                      (unsigned)sid, (unsigned)seq, (unsigned)SHOP_ID);
        return;
    }
    if (g_pending.active && g_pending.packet.matches(sid, seq)) {
        g_delivered_count++;
        Serial.printf("[NODE][ACK] application ACK matched shop=%u seq=%u from G%u rssi=%d dBm after %u attempt(s), %lu ms -- DELIVERED (gateway accepted the packet)\n",
                      (unsigned)sid, (unsigned)seq, (unsigned)from_gw, (int)rssi,
                      (unsigned)g_pending.attempts,
                      (unsigned long)(now_ms - g_pending.first_sent_ms));
        g_pending.active = false;
        return;
    }
    if (g_pending.active) {
        Serial.printf("[NODE][ACK] ignored non-matching/late ACK shop=%u seq=%u from G%u (waiting for seq=%u)\n",
                      (unsigned)sid, (unsigned)seq, (unsigned)from_gw,
                      (unsigned)g_pending.packet.sequence_number);
    } else {
        Serial.printf("[NODE][ACK] ignored ACK shop=%u seq=%u from G%u (nothing pending: duplicate/late ACK, e.g. from the second gateway)\n",
                      (unsigned)sid, (unsigned)seq, (unsigned)from_gw);
    }
}

void tickRetry(uint32_t now_ms) {
    if (!g_pending.active) return;
    if ((uint32_t)(now_ms - g_pending.sent_at_ms) < NODE_ACK_TIMEOUT_MS) return;

    // ACK timeout for this attempt.
    Serial.printf("[NODE][TX] attempt %u/%u: NO application ACK within %lu ms (seq=%u; this attempt's radio result: G1=%s G2=%s)\n",
                  (unsigned)g_pending.attempts, (unsigned)(NODE_ACK_MAX_RETRIES + 1),
                  (unsigned long)NODE_ACK_TIMEOUT_MS, (unsigned)g_pending.packet.sequence_number,
                  radioStateText(g_attempt_radio[0]),
                  g_backup_configured ? radioStateText(g_attempt_radio[1]) : "n/a(primary-only)");

    if (g_pending.attempts < (NODE_ACK_MAX_RETRIES + 1)) {
        retryTransmit(now_ms);
        return;
    }
    g_gaveup_count++;
    Serial.printf("[NODE][TX] FINAL: NOT DELIVERED shop=%u seq=%u after %u attempts / %lu ms -- no application ACK from any gateway; giving up on this packet, next one at the regular interval (delivered=%lu gave_up=%lu)\n",
                  (unsigned)g_pending.packet.shop_id,
                  (unsigned)g_pending.packet.sequence_number,
                  (unsigned)g_pending.attempts,
                  (unsigned long)(now_ms - g_pending.first_sent_ms),
                  (unsigned long)g_delivered_count, (unsigned long)g_gaveup_count);
    Serial.printf("[NODE][TX]   last radio result: G1=%s G2=%s  (radio OK != packet accepted; only an application ACK proves acceptance)\n",
                  radioStateText(g_radio_last[0]),
                  g_backup_configured ? radioStateText(g_radio_last[1]) : "n/a(primary-only)");
    if (g_radio_last[0] == 2) {
        Serial.println(F("[NODE][TX]   G1 radio FAIL => G1's radio did not MAC-acknowledge our frame: check G1 powered, same channel (compare the [WIFI]/[ESPNOW] 'channel' lines on BOTH boards), G1 MAC correct, antenna/distance (try 1-3 m apart), power supply."));
    } else if (g_radio_last[0] == 1) {
        Serial.println(F("[NODE][TX]   G1 radio OK but no app ACK => frame reached G1's radio. Look at G1's log: [GW][RX] reason (unknown source MAC / shop_id mismatch / structural reject), or '[GW][ACK] ... radio=FAIL' (G1's ACK could not reach us)."));
    }
    g_pending.active = false;     // give up; main loop schedules the next packet
}

// Drain frames queued by the receive callback (ACK / TIME_SYNC / CMD).
void drainNodeRx(uint32_t now_ms) {
    while (g_rx_tail != g_rx_head) {
        NodeRxEvent& ev = g_rx_ring[g_rx_tail];
        uint8_t  ack_sid; uint16_t ack_seq;
        uint32_t epoch;
        ControlCommand cmd;
        if (parseAckFromJson(ev.data, ev.len, ack_sid, ack_seq)) {
            handleAck(ev.from_gw, ack_sid, ack_seq, ev.rssi, now_ms);
        } else if (parseTimeSyncFromJson(ev.data, ev.len, epoch)) {
            g_time_sync_epoch = epoch;
            g_time_sync_flag  = true;
        } else if (parseControlCommandFromJson(ev.data, ev.len, cmd)) {
            // Fast application-level receipt ACK. This is separate from the
            // ESP-NOW MAC send callback and lets the gateway distinguish
            // "CMD reached the node" from "CMD_RESULT is still pending".
            // Queue it before the CMD_RESULT so the gateway can stop retrying
            // the same command while the node applies the fan level.
            String cmd_ack = serializeControlAckToJson(cmd.command_id, cmd.shop_id);
            if (!queueFrame((const uint8_t*)cmd_ack.c_str(), cmd_ack.length(), now_ms)) {
                Serial.printf("[NODE][CMD_ACK] queue failed command_id=%s shop=%u\n",
                              cmd.command_id, (unsigned)cmd.shop_id);
            } else {
                Serial.printf("[NODE][CMD_ACK] queued command_id=%s shop=%u\n",
                              cmd.command_id, (unsigned)cmd.shop_id);
            }

            uint8_t head = g_cmd_head;
            uint8_t next_head = (uint8_t)((head + 1) % CMD_RING_SIZE);
            if (next_head == g_cmd_tail) g_cmd_tail = (uint8_t)((g_cmd_tail + 1) % CMD_RING_SIZE);
            g_cmd_ring[head].used = true;
            g_cmd_ring[head].cmd  = cmd;
            g_cmd_head = next_head;
        }
        // else: unknown message type -- ignored
        g_rx_tail = (uint8_t)((g_rx_tail + 1) % NODE_RX_RING);
    }
    if (g_rx_dropped) {
        Serial.printf("[NODE][RX] WARNING: %lu inbound frame(s) dropped (RX ring full)\n", (unsigned long)g_rx_dropped);
        g_rx_dropped = 0;
    }
}

// ===========================================================================
// Radio-level status reporting (main loop; the callback only records state)
// ===========================================================================
void tickRadioStatus(uint32_t now_ms) {
    static uint32_t last_banner_ms = 0;
    for (uint8_t i = 0; i < 2; i++) {
        if (i == 1 && !g_backup_configured) continue;
        uint8_t cur = g_radio_last[i];
        if (cur != g_radio_logged[i] && cur != 0) {
            g_radio_logged[i] = cur;
            Serial.printf("[NODE][RADIO] G%u radio link -> %s (ok=%lu fail=%lu)%s\n",
                          (unsigned)(i + 1), radioStateText(cur),
                          (unsigned long)g_radio_ok_count[i], (unsigned long)g_radio_fail_count[i],
                          (cur == 2 && i == 1) ? "  [expected while G2 is powered off / not on this channel]" : "");
        }
    }
    if (!g_backup_configured && (now_ms - last_banner_ms) >= 30000UL) {
        last_banner_ms = now_ms;
        Serial.println(F("[NODE][CONFIG] *** PRIMARY-ONLY MODE -- FAILOVER NOT OPERATIONAL (BACKUP_GATEWAY_MAC not set) ***"));
    }
}

// ===========================================================================
// Time sync consumption (set in callback, applied here in main loop)
// ===========================================================================
// Sanity threshold for "this epoch value is a real wall-clock time".
// Anything below this is treated as "unsynchronized". The gateway uses the
// same threshold when broadcasting TIME_SYNC (it sends epoch=0 when NTP has
// not converged). The threshold is November 2022 in Unix seconds -- any
// real timestamp from 2022 onward is above this value.
#define TIME_SYNC_VALID_EPOCH_THRESHOLD  1669852800U   // 2022-12-01 00:00:00 UTC

void tickTimeSync(uint32_t now_ms) {
    if (g_time_sync_flag) {
        g_time_sync_flag = false;
        // Defect C (time synchronization):
        // The previous version set g_time_synced = true unconditionally,
        // including when the gateway sent epoch=0 (meaning "I, the gateway,
        // have not synced to NTP yet"). That made the node believe it had a
        // real wall-clock value when it actually had 0, and stamped packets
        // with (0 + uptime_seconds) -- a 1970 timestamp. Fix: only mark as
        // synchronized when the received epoch passes a sanity threshold.
        if (g_time_sync_epoch >= TIME_SYNC_VALID_EPOCH_THRESHOLD) {
            g_time_synced     = true;
            g_epoch_at_sync   = g_time_sync_epoch;
            g_millis_at_sync   = now_ms;
            Serial.printf("[NODE][TIME] synchronized to epoch=%lu at millis=%lu\n",
                          (unsigned long)g_epoch_at_sync, (unsigned long)now_ms);
        } else {
            // Gateway sent epoch=0 (NTP not yet converged). Stay unsynced.
            Serial.printf("[NODE][TIME] received TIME_SYNC epoch=%lu (below threshold %lu) -- still unsynchronized\n",
                          (unsigned long)g_time_sync_epoch,
                          (unsigned long)TIME_SYNC_VALID_EPOCH_THRESHOLD);
        }
    }
    // If we have not been synced for a long time, log a periodic reminder.
    if (!g_time_synced &&
        (now_ms - g_last_time_sync_req_ms) >= TIME_SYNC_RETRY_INTERVAL_MS) {
        g_last_time_sync_req_ms = now_ms;
        Serial.println(F("[NODE][TIME] not yet synchronized -- sending timestamp=0 (documented convention)"));
    }
}

// ===========================================================================
// Sensor sampling (non-blocking)
// ===========================================================================
void tickSensors(uint32_t now_ms) {
    // IR -- poll continuously (fast, non-blocking).
    String outcome = ir_counter.tick(now_ms);
    if (outcome == F("ENTRY") || outcome == F("EXIT")) {
        Serial.printf("[NODE][IR] %s -- count=%ld  %s\n",
                      outcome.c_str(), (long)ir_counter.count(),
                      ir_counter.snapshot().c_str());
        // Occupancy is telemetry only. Fan decisions are made centrally.
    } else if (outcome == F("DISCARD")) {
        Serial.printf("[NODE][IR] DISCARD  %s\n", ir_counter.snapshot().c_str());
    }

    // DHT sensor (type selected in NodeConfig.h)
    float t, h;
    if (dht_sensor.read(now_ms, t, h)) {
        g_last_temp_c = t; g_have_temp = true;
        g_last_hum_pct = h; g_have_hum  = true;
    }

    // ACS712
    // Pass the actually applied PWM level into the reader. While OFF, the
    // reader retains the shop's standing-current reference; while ON, it adds
    // the absolute fan-induced change to that baseline.
    acs712.setFanLevel(fan.appliedLevel());

    // Keep the last GOOD reading if the newest ADC window is saturated.
    // ACS712Reader exposes saturation separately; do not copy an untrusted
    // saturated value into the packet cache.
    float a;
    if (acs712.read(now_ms, a)) {
        if (!acs712.last_read_saturated() && !isnan(a) && !isinf(a)) {
            g_last_current_a = a;
            g_have_current = true;
        } else {
            static uint32_t last_acs_reject_log_ms = 0;
            if (now_ms - last_acs_reject_log_ms >= 5000UL) {
                Serial.println(F("[NODE][SENSORS] ACS712 reading rejected (ADC saturation/invalid value); keeping last valid current."));
                last_acs_reject_log_ms = now_ms;
            }
        }
    }

    // MQ-135 (Shop 1 only)
#if SHOP_ID == 1
    int32_t mq;
    if (mq135.read(now_ms, mq)) {
        g_last_mq135 = mq;
        g_have_mq135 = true;

        // Keep 0 and 4095 as real raw ADC observations (the packet contract
        // permits [0..4095]); warn because an ADC rail means clipping or a
        // possible wiring/sensor fault, not a calibrated gas concentration.
        if (mq135.sampled_this_call() && mq135.last_read_at_rail()) {
            Serial.printf(
                "[NODE][MQ135] ADC rail endpoint observed: %ld; reporting raw value, but concentration may be outside the measurable range. Check sensor/divider/wiring.\n",
                (long)mq);
        }
    }
#endif
}

// ===========================================================================
// CONTROL-PLANE: drain incoming CMD ring and process each command.
// ===========================================================================
// For each CMD in the ring:
//   1. Validate shop_id (must match SHOP_ID), protocol version, command_type,
//      and fan_level range.
//   2. If the command_id is in the dedup ring, skip (the result was already
//      generated; if the gateway wants it again, it will re-request via
//      Flask -- we just don't re-execute). Send a fresh CMD_RESULT anyway
//      so the gateway gets a response it can forward to Flask.
//   3. If not a duplicate, apply the PWM via FanController.
//   4. Build a CMD_RESULT and queue it on g_pending_result for the retry
//      loop to send.
//   5. Remember the command_id in the dedup ring.
// ===========================================================================
void processIncomingCommands(uint32_t now_ms) {
    while (g_cmd_tail != g_cmd_head) {
        CmdEvent ev = g_cmd_ring[g_cmd_tail];
        g_cmd_tail = (uint8_t)((g_cmd_tail + 1) % CMD_RING_SIZE);
        if (!ev.used) continue;
        ev.used = false;

        ControlCommand& c = ev.cmd;
        Serial.printf("[NODE][CMD] received command_id=%s shop=%u type=%s fan=%d issued_at=%lu\n",
                      c.command_id, (unsigned)c.shop_id, c.command_type,
                      (int)c.fan_level, (unsigned long)c.issued_at);

        // Validate
        ControlValidationResult vr = validateControlCommand(c);
        ControlResult result = {};
        strncpy(result.command_id, c.command_id, COMMAND_ID_BUF_SIZE - 1);
        result.command_id[COMMAND_ID_BUF_SIZE - 1] = '\0';
        result.shop_id = c.shop_id;
        result.executed_at = currentTimestamp(now_ms);

        if (c.shop_id != SHOP_ID) {
            // Wrong shop. This should not happen (the gateway should only
            // route CMDs to the matching shop), but be defensive.
            strncpy(result.status, CommandStatus::FAILED, sizeof(result.status) - 1);
            strncpy(result.error,  CommandError::WRONG_SHOP, sizeof(result.error) - 1);
            result.applied_fan_level = fan.appliedLevel();   // current state (may be -1)
            Serial.printf("[NODE][CMD] REJECT wrong shop (got %u, expected %u)\n",
                          (unsigned)c.shop_id, (unsigned)SHOP_ID);
        }
        else if (!vr.ok) {
            strncpy(result.status, CommandStatus::FAILED, sizeof(result.status) - 1);
            strncpy(result.error,  vr.reason_string().c_str(), sizeof(result.error) - 1);
            result.applied_fan_level = fan.appliedLevel();
            Serial.printf("[NODE][CMD] REJECT invalid command: %s\n", vr.reason_string().c_str());
        }
        else if (isDuplicateCommand(c.command_id)) {
            // Duplicate -- do NOT re-execute, but still return the current
            // applied state so the gateway has a result to forward.
            strncpy(result.status, CommandStatus::EXECUTED, sizeof(result.status) - 1);
            result.error[0] = '\0';
            result.applied_fan_level = fan.appliedLevel();
            Serial.printf("[NODE][CMD] DUPLICATE command_id=%s -- not re-applied, returning current state\n",
                          c.command_id);
        }
        else if (!FAN_INSTALLED || !fan.isAttached()) {
            strncpy(result.status, CommandStatus::FAILED, sizeof(result.status) - 1);
            strncpy(result.error,  CommandError::HARDWARE_NOT_READY, sizeof(result.error) - 1);
            result.applied_fan_level = -1;
            Serial.println(F("[NODE][CMD] REJECT fan not installed / not attached"));
        }
        else {
            // Apply
            int8_t applied = fan.applyLevel(c.fan_level);
            if (applied < 0) {
                strncpy(result.status, CommandStatus::FAILED, sizeof(result.status) - 1);
                strncpy(result.error,  CommandError::INVALID_LEVEL, sizeof(result.error) - 1);
                result.applied_fan_level = fan.appliedLevel();
            } else {
                strncpy(result.status, CommandStatus::EXECUTED, sizeof(result.status) - 1);
                result.error[0] = '\0';
                result.applied_fan_level = applied;
                // Remember the command_id so duplicates don't re-execute
                rememberCommand(c.command_id);
                Serial.printf("[NODE][CMD] EXECUTED command_id=%s applied_level=%d\n",
                              c.command_id, (int)applied);
            }
        }

        // Queue the result for the retry loop to send.
        g_pending_result.active     = true;
        g_pending_result.result      = result;
        g_pending_result.attempts    = 0;
        g_pending_result.sent_at_ms  = 0;
        // Send immediately on the next tickResultRetry call.
    }
}

// ===========================================================================
// CONTROL-PLANE: send the pending CMD_RESULT to the gateway with bounded
// retry (1 initial + 3 retries, 1 s timeout -- same as telemetry ACK policy).
// ===========================================================================
#define CMD_RESULT_MAX_ATTEMPTS  4
#define CMD_RESULT_TIMEOUT_MS    1000UL

void sendPendingResult(uint32_t now_ms) {
    if (!g_pending_result.active) return;
    if (g_pending_result.attempts == 0) {
        g_pending_result.attempts++;
        g_pending_result.sent_at_ms = now_ms;
    } else if ((now_ms - g_pending_result.sent_at_ms) < CMD_RESULT_TIMEOUT_MS) {
        return;   // wait for ACK-equivalent: radio send done; just wait the timeout
    } else {
        if (g_pending_result.attempts >= CMD_RESULT_MAX_ATTEMPTS) {
            Serial.printf("[NODE][CMD_RESULT] exhausted retries for command_id=%s -- giving up\n",
                          g_pending_result.result.command_id);
            g_pending_result.active = false;
            return;
        }
        g_pending_result.attempts++;
        g_pending_result.sent_at_ms = now_ms;
    }
    String json = serializeControlResultToJson(g_pending_result.result);
    if (json.length() > ESPNOW_PAYLOAD_LIMIT_BYTES) {
        Serial.printf("[NODE][CMD_RESULT] TOO LARGE %u bytes -- dropping\n",
                      (unsigned)json.length());
        g_pending_result.active = false;
        return;
    }
    queueFrame((const uint8_t*)json.c_str(), json.length(), now_ms);
    Serial.printf("[NODE][CMD_RESULT] queued attempt %u/%u command_id=%s status=%s applied=%d size=%u\n",
                  (unsigned)g_pending_result.attempts, (unsigned)CMD_RESULT_MAX_ATTEMPTS,
                  g_pending_result.result.command_id,
                  g_pending_result.result.status,
                  (int)g_pending_result.result.applied_fan_level,
                  (unsigned)json.length());
}

// The whole retry cycle must fit inside one telemetry interval, otherwise a new
// packet would be due while the previous one is still being retried.
static_assert(((uint64_t)NODE_ACK_MAX_RETRIES + 1ULL) * (uint64_t)NODE_ACK_TIMEOUT_MS < (uint64_t)TX_INTERVAL_MS,
              "(1 + NODE_ACK_MAX_RETRIES) * NODE_ACK_TIMEOUT_MS must be < TX_INTERVAL_MS (NodeConfig.h)");

// ===========================================================================
// Arduino setup / loop
// ===========================================================================
void setup() {
    Serial.begin(SERIAL_BAUD_RATE);
    delay(200);
    Serial.println();
    Serial.println(F("=========================================="));
    Serial.print(F("[NODE] ShopNode firmware booting -- SHOP_ID="));
    Serial.println(SHOP_ID);
    Serial.print(F("[NODE] Firmware compiled against Arduino-ESP32 Core v3.x"));
    Serial.println(F(" (callbacks use the v3.x signatures)"));
    Serial.print(F("[NODE] Build target: ESP32S3 Dev Module"));
    Serial.println();

    ir_counter.begin();
    dht_sensor.begin();
    acs712.begin();
    Serial.printf("[NODE] DHT sensor configured as %s on GPIO %u.\n", (DHT_TYPE == DHT11 ? "DHT11" : "DHT22"), (unsigned)DHT_PIN);
#if SHOP_ID == 1
    mq135.begin();
    Serial.println(F("[NODE] MQ-135 enabled (Shop 1 only)."));
    Serial.printf("[NODE] MQ-135 startup warm-up: %lu seconds; telemetry stays null until the first post-warm-up sample.\n",
                  (unsigned long)(MQ135_WARMUP_MS / 1000UL));
    Serial.println(F("[NODE] Initial sensor conditioning/burn-in (project guidance: 24-48h) is separate from the 3-minute warm-up after each power-up."));
    Serial.println(F("[NODE] MQ-135 values are raw ADC readings, NOT calibrated gas concentrations."));
#else
    Serial.println(F("[NODE] MQ-135 not present on this shop -- mq135_raw_adc will be null."));
#endif

    // Fan PWM init (master prompt §4). If FAN_INSTALLED is false, this is
    // a no-op and applyLevel() will return -1; CMD_RESULT will report
    // HARDWARE_NOT_READY.
    if (FAN_INSTALLED) {
        fan.begin();
        Serial.printf("[NODE] Fan controller attached at GPIO %u (PWM %lu Hz, %u bits).\n",
                      (unsigned)FAN_GATE_PIN, (unsigned long)FAN_PWM_FREQ_HZ,
                      (unsigned)FAN_PWM_RESOLUTION_BITS);
        Serial.println(F("[NODE] Fan control is command-only; waiting for gateway SET_FAN_LEVEL."));
    } else {
        Serial.println(F("[NODE] Fan NOT installed -- CMD_RESULT will report HARDWARE_NOT_READY."));
    }

    if (!initWifiForEspNow() || !initEspNow()) {
        // Repeat the message so it is visible even if the Serial Monitor was
        // opened after boot. The scroll-back above has the exact reason.
        while (true) {
            Serial.println(F("[NODE] FATAL: Wi-Fi/ESP-NOW/configuration init failed. Stopped. See [NODE][CONFIG]/[MAC]/[ESPNOW] lines above, fix NodeConfig.h/WifiSecrets.h and re-upload."));
            delay(5000);
        }
    }

    Serial.printf("[NODE][CONFIG] telemetry interval=%lu ms, ACK timeout=%lu ms, max retransmissions=%u, backup (G2) copy delayed %lu ms\n",
                  (unsigned long)TX_INTERVAL_MS, (unsigned long)NODE_ACK_TIMEOUT_MS,
                  (unsigned)NODE_ACK_MAX_RETRIES, (unsigned long)NODE_BACKUP_SEND_DELAY_MS);

    // First transmission: TX_INTERVAL_MS + stagger offset from boot.
    g_next_tx_ms = millis() + TX_INTERVAL_MS + TX_STAGGER_OFFSET_MS;

    Serial.println(F("[NODE] setup complete."));
    Serial.println(F("=========================================="));
}

void loop() {
    uint32_t now = millis();

    // 0. Wi-Fi link maintenance + radio status (non-blocking)
    // (A background Wi-Fi re-scan hops channels, so it is not STARTED while a
    //  packet is pending or frames are still queued for the radio.)
    wsnWifiTick("NODE", now, !g_pending.active && !nodeTxBusy());
    tickRadioStatus(now);

    // 0b. Inbound ACK / TIME_SYNC / CMD frames queued by the radio callback.
    //     Must run BEFORE tickRetry() so a just-arrived ACK is seen first.
    drainNodeRx(now);

    // 1. Time sync consumption
    tickTimeSync(now);

    // 2. Sensors (non-blocking; respects per-sensor intervals internally)
    tickSensors(now);

    // 3. Retry/ACK management for the pending telemetry packet
    tickRetry(now);

    // 4. Schedule telemetry independently of sensor startup success.
    //    Each unavailable sensor is serialized as JSON null until its first
    //    valid sample. The shared PacketContract allows Shop 1 to carry a null
    //    MQ-135 value during startup; the Gateway ACKs/tracks the Node but does
    //    not forward that incomplete reading to the unchanged Flask backend.
    //    Once a valid MQ-135 sample exists, normal forwarding begins.
    //    Temporary read failures retain the last known-good cached value.
    if (!g_pending.active &&
        (int32_t)(now - g_next_tx_ms) >= 0) {
        startTransmit(now);
        g_next_tx_ms = now + TX_INTERVAL_MS;
    }

    // 5. CONTROL-PLANE: process any incoming CMD packets and apply fan PWM
    processIncomingCommands(now);

    // 5b. Complete any non-blocking fan startup boost without delaying radio
    //     processing, sensor updates, or telemetry scheduling.
    fan.tick(now);

    // 6. CONTROL-PLANE: send the pending CMD_RESULT (with bounded retry)
    sendPendingResult(now);

    // 7. Release at most one queued ESP-NOW frame (G1 first, then delayed G2).
    tickNodeTx(now);

    // Yield to lower-priority tasks; keeps ESP-NOW + Wi-Fi alive.
    delay(1);
}
