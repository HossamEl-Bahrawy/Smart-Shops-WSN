/*
 * GatewayConfig.h  --  Central ESP32 gateway configuration.
 *
 * IMPORTANT -- READ BEFORE FIRST UPLOAD
 * =====================================
 * 1. Set the three SHOP_X_MAC values to the real MAC addresses printed on
 *    the Serial Monitor of each shop node at boot. Do NOT invent MACs.
 *    All-00 placeholders are rejected (that shop is simply not recognised).
 * 2. Put the (hidden) WIFI_SSID / WIFI_PASSWORD of the laptop's network in a
 *    local WifiSecrets.h (copy WifiSecrets.h.example). The ESP-NOW peers MUST
 *    share the gateway's Wi-Fi channel; the gateway reports its real channel.
 * 3. Set LAPTOP_IP to the laptop's IP on the same network. The gateway
 *    HTTP-POSTs accepted readings to http://<LAPTOP_IP>:<FLASK_PORT>/api/readings
 *    and node-status transitions to http://<LAPTOP_IP>:<FLASK_PORT>/api/node_status
 * 4. Confirm NOMINAL_DC_VOLTAGE_V with the hardware team. The simulator
 *    used 12.0 V as a synthetic assumption; this is a PLACEHOLDER. While it
 *    is 0.0f, the gateway will NOT enforce V*I consistency (semantic
 *    check skipped). Power is still forwarded as whatever the node sent
 *    (null if the node also has it null).
 *
 * Selected board:  ESP32-S3 Dev Module (see docs/README_Arduino_IDE.md).
 * Selected core:   Arduino-ESP32 v3.x (verified against v3.3.12).
 */

#pragma once
#ifndef WSN_GATEWAY_CONFIG_H
#define WSN_GATEWAY_CONFIG_H

#include <Arduino.h>

// ===========================================================================
// ACTIVE/PASSIVE GATEWAY REDUNDANCY
// ===========================================================================
// Use the SAME gateway firmware on both ESP32-S3 boards.
// Gateway 1 (preferred primary): GATEWAY_ID = 1
// Gateway 2 (standby):           GATEWAY_ID = 2
// Each board must contain the OTHER gateway board's real station MAC.
#define GATEWAY_ID                    1
// PEER_GATEWAY_MAC = the OTHER gateway's real station MAC ("AA:BB:CC:DD:EE:FF").
//   On Gateway 1 put Gateway 2's MAC here; on Gateway 2 put Gateway 1's MAC.
//   "00:00:00:00:00:00" = not configured: redundancy is NOT operational and
//   the firmware says so (see GATEWAY_ALLOW_STANDALONE below).
#define PEER_GATEWAY_MAC              "00:00:00:00:00:00"
// Heartbeat period and failure timeout are INDEPENDENT of telemetry timing
// (nodes: TX_INTERVAL_MS / NODE_ACK_TIMEOUT_MS in NodeConfig.h).
#define GATEWAY_HEARTBEAT_INTERVAL_MS 2000UL
#define GATEWAY_FAILOVER_TIMEOUT_MS   15000UL
// Standby ACK offset: both gateways hear every node packet and both send an
// application ACK. G2's ACK is delayed by this many ms (non-blocking) so the
// two ACK frames do not collide at the node.
#define GATEWAY2_ACK_OFFSET_MS        15UL
// A shop is declared OFFLINE after this long without a valid packet. Keep it
// >= 3 x the node's TX_INTERVAL_MS (20 s) so one lost packet cannot flap it.
#define GATEWAY_NODE_OFFLINE_TIMEOUT_MS 60000UL
#define GATEWAY_PRIMARY_START_GRACE_MS 3000UL

// --- Recovery policy (defined explicitly; prevents rapid role switching) ----
// When G1 comes back while G2 is ACTIVE:
//   * G2 steps down only after it has heard GATEWAY_RECOVERY_HEARTBEATS
//     CONSECUTIVE G1 heartbeats (each within the failover timeout) AND has
//     been ACTIVE for at least GATEWAY_MIN_ACTIVE_HOLD_MS. A flapping/lossy G1
//     link therefore cannot make G2 bounce ACTIVE<->PASSIVE.
//   * G1 does NOT become ACTIVE while it hears G2 reporting ACTIVE. It waits
//     for G2 to step down (G2 announces it immediately), so the two are not
//     both forwarding to Flask. If G2 has not stepped down after
//     GATEWAY_PEER_ACTIVE_YIELD_WAIT_MS, G1 preempts anyway (logged as a
//     warning) so a one-way radio link cannot leave G1 passive forever.
#define GATEWAY_RECOVERY_HEARTBEATS        3
#define GATEWAY_MIN_ACTIVE_HOLD_MS         10000UL
#define GATEWAY_PEER_ACTIVE_YIELD_WAIT_MS  20000UL

// PEER_GATEWAY_MAC unset:
//   true  : Gateway 1 runs STANDALONE (ACTIVE, no failover) and logs
//           "REDUNDANCY NOT OPERATIONAL" every 30 s. Gateway 2 NEVER promotes
//           itself without a configured peer (it could not know whether G1 is
//           alive, which would create a split-brain).
//   false : a gateway with no valid peer MAC refuses to start.
#define GATEWAY_ALLOW_STANDALONE      true

#if (GATEWAY_ID != 1) && (GATEWAY_ID != 2)
  #error "GATEWAY_ID must be 1 (preferred primary) or 2 (standby)"
#endif

// ===========================================================================
// 1.  SHOP NODE MAC ADDRESSES  (MUST be replaced with real values)
// ===========================================================================
// Read these from each node's Serial Monitor at boot. Format:
//   "AA:BB:CC:DD:EE:FF" (case-insensitive). The all-00 placeholders below
// are intentionally rejected by the firmware so the gateway cannot
// silently misattribute packets.
// SHOP_1_MAC below is the Shop 1 node MAC observed in the first bring-up
// test; verify against YOUR node's "[NODE][MAC] this node's MAC = ..." line.
#define SHOP_1_MAC   "00:00:00:00:00:00"
#define SHOP_2_MAC   "00:00:00:00:00:00"
#define SHOP_3_MAC   "00:00:00:00:00:00"

// ===========================================================================
// 2.  WI-FI CREDENTIALS  (the laptop's local network)
// ===========================================================================
// Credentials live in a LOCAL secrets file. Copy WifiSecrets.h.example to
// WifiSecrets.h (same folder) and edit it. WifiSecrets.h is excluded by
// .gitignore and must never be committed or printed. The network may be
// HIDDEN (no extra flag needed; see WifiRadio.h). When WifiSecrets.h is absent
// the sketch still compiles (a compile-time message is shown) but Wi-Fi is NOT
// attempted and the gateway prints a clear diagnostic.
#if __has_include("WifiSecrets.h")
  #include "WifiSecrets.h"          // must define WIFI_SSID / WIFI_PASSWORD
  #define WSN_WIFI_SECRETS_PRESENT 1
  #if !defined(WIFI_SSID) || !defined(WIFI_PASSWORD)
    #error "WifiSecrets.h must define both WIFI_SSID and WIFI_PASSWORD (see WifiSecrets.h.example)"
  #endif
#else
  #define WSN_WIFI_SECRETS_PRESENT 0
  #define WIFI_SSID       ""                     
  #define WIFI_PASSWORD   ""
  #pragma message("CentralGateway: WifiSecrets.h not found -- Wi-Fi will NOT be attempted (copy WifiSecrets.h.example)")
#endif
#define WIFI_CONNECT_TIMEOUT_MS   15000UL   // hidden SSID needs a full all-channel directed scan
#define WIFI_RETRY_INTERVAL_MS    60000UL   // background re-association period while not associated
// Optional: AP's 2.4 GHz channel (1..13) to speed up a hidden-SSID connection; 0 = scan all.
#define WIFI_CHANNEL_HINT         0
// Channel used ONLY while NOT associated. MUST equal ESPNOW_FALLBACK_CHANNEL in
// NodeConfig.h. When associated, ESP-NOW follows the AP's real channel.
#define ESPNOW_FALLBACK_CHANNEL   1

// ===========================================================================
// 3.  LAPTOP / FLASK BACKEND  (D-18: Alaa-selected HTTP contract)
// ===========================================================================
// Plain HTTP only for this prototype (per master prompt §11).
//
// Set this to the laptop's Wi-Fi IPv4 address on the SAME network as the
// gateway. Set LAPTOP_IP to your backend host before flashing.
// Flask must listen on 0.0.0.0 and the Windows firewall must allow inbound TCP
// traffic on FLASK_PORT from the gateway.
#define LAPTOP_IP                  "192.0.2.1"   // backend laptop Wi-Fi IPv4 (verify with ipconfig)
#define FLASK_PORT                 5000
#define READINGS_ENDPOINT          "/api/readings"
#define STATUS_ENDPOINT            "/api/node_status"
// Control-plane routes (master prompt §5).
#define CONTROL_NEXT_ENDPOINT      "/api/control/commands/next"
#define CONTROL_RESULT_ENDPOINT    "/api/control/commands/result"   // body carries command_id
// HTTP is performed from the same loop that sends the node ACKs, so a stalled
// request delays ACKs. Keep connect+read well under the node's ACK timeout
// (NODE_ACK_TIMEOUT_MS = 3000). Worst case blocking per request =
// HTTP_CONNECT_TIMEOUT_MS + HTTP_TIMEOUT_MS = 2.5 s.
#define HTTP_CONNECT_TIMEOUT_MS     1000UL
#define HTTP_TIMEOUT_MS             1500UL

// HTTP forward-failure policy (D-10): bounded in-RAM queue with retry/backoff.
// See DECISION_LOG.md D-10 for the full rationale.
#define HTTP_QUEUE_CAPACITY           64       // bounded; older entries dropped on overflow
#define HTTP_RETRY_INTERVAL_MS         5000UL  // backoff between queue retries
#define HTTP_QUEUE_DROP_ON_OVERFLOW    true    // drop OLDEST on overflow (lose data, log loudly)
// Queue is RAM-only. After a gateway reboot the queue is lost (documented
// data-loss limitation -- see DECISION_LOG.md D-10).

// ===========================================================================
// 4.  VALIDATION CONFIG
// ===========================================================================
// If 0.0, the power = V * I consistency check is skipped (per NodeConfig.h).
// Smart Logic integration (2026-10-21, binding owner decision §6.2): the node
// supply bus is a CONSTANT 5.0 V -> the node sends power_w = 5.0 * current_a
// and the gateway power-consistency check uses the same constant.
#define NOMINAL_DC_VOLTAGE_V   5.0f    // fixed node bus (owner §6.2)
#define POWER_CONSISTENCY_CHECK  (NOMINAL_DC_VOLTAGE_V > 0.0f)

// ===========================================================================
// 5.  TIME-SYNC BROADCAST (D-03)
// ===========================================================================
// The gateway pushes TIME_SYNC at boot and every TIME_SYNC_INTERVAL_MS.
// Nodes use this to stamp packet timestamps. Until the first sync arrives,
// nodes send timestamp=0 (documented convention).
#define TIME_SYNC_INTERVAL_MS   60000UL

// ===========================================================================
// 6.  SERIAL
// ===========================================================================
#define SERIAL_BAUD_RATE   115200

// ===========================================================================
// 7.  CONTROL-PLANE: HTTP polling + ESP-NOW dispatch (master prompt §5, §6)
// ===========================================================================
// The gateway polls Flask for pending control commands at this interval.
// This is SEPARATE from the telemetry HTTP queue -- control polling uses
// its own scheduling and never blocks the telemetry queue.
#define CONTROL_POLL_INTERVAL_MS         5000UL     // default 5 s
#define CONTROL_POLL_TIMEOUT_MS           1500UL     // per-request read timeout (see HTTP note above)
// Bounded retry for ESP-NOW command dispatch to a node. The node's CMD_RESULT
// is awaited with this timeout; on timeout, retry the CMD up to this many times.
#define CONTROL_DISPATCH_TIMEOUT_MS       3000UL     // retry only if node has not sent CMD_ACK
#define CONTROL_DISPATCH_MAX_RETRIES      2          // 1 initial + 2 = 3 attempts total
#define CONTROL_RESULT_TIMEOUT_AFTER_ACK_MS 8000UL   // after CMD_ACK, wait for CMD_RESULT without re-dispatching
// On dispatch exhaustion, mark the command as TIMEOUT and report to Flask.
// If the node is OFFLINE (no valid packet in OFFLINE_TIMEOUT_MS), skip
// dispatch entirely and immediately report FAILED with reason="NODE_OFFLINE".
// Bounded ring of recently-dispatched command_ids to prevent the gateway
// from re-dispatching the same command if Flask's polling returns a stale
// entry (shouldn't happen, but be defensive).
#define GW_COMMAND_DEDUP_WINDOW          32
// Bounded list of in-flight commands awaiting CMD_RESULT.
#define GW_INFLIGHT_COMMANDS_MAX         8

#endif  // WSN_GATEWAY_CONFIG_H
