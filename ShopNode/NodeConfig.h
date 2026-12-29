/*
 * NodeConfig.h  --  Per-shop-node configuration for ShopNode.ino.
 *
 * IMPORTANT  --  READ BEFORE FIRST UPLOAD
 * =======================================
 * 1. Set SHOP_ID to 1, 2, or 3 before uploading the shared firmware to the
 *    matching physical board. Each shop node must use a different SHOP_ID.
 * 2. Set GATEWAY_MAC (Gateway 1) and BACKUP_GATEWAY_MAC (Gateway 2) to the
 *    real station MACs printed by each gateway's Serial Monitor at boot.
 *    DO NOT invent a MAC address. The 00:00:00:00:00:00 placeholder is
 *    rejected by the firmware (see section 2 for primary-only test mode).
 * 3. Put the SAME hidden-network WIFI_SSID / WIFI_PASSWORD as the gateways in
 *    a local WifiSecrets.h (copy WifiSecrets.h.example). ESP-NOW requires all
 *    peers to share the same radio channel; the channel is determined by the
 *    AP the gateways and nodes associate with (see WifiRadio.h).
 * 4. Verify all GPIO pin assignments against the physical wiring of the
 *    specific board you are using (ESP32-S3 Dev Module by default).
 *    Sensor GPIOs are aligned with the supplied sensor test sketch:
 *    DHT11 GPIO4, ACS712 GPIO1, MQ-135 GPIO2, IR entry GPIO12, IR exit GPIO13,
 *    and fan PWM GPIO7. Verify these against the physical wiring.
 *
 * Selected board:  ESP32-S3 Dev Module (see docs/README_Arduino_IDE.md).
 * Selected core:   Arduino-ESP32 v3.x (verified against v3.3.12).
 */

#pragma once
#ifndef WSN_NODE_CONFIG_H
#define WSN_NODE_CONFIG_H

#include <Arduino.h>

// ===========================================================================
// 1.  SHOP IDENTITY  (MUST be edited per board)
// ===========================================================================
#ifndef SHOP_ID
  #define SHOP_ID   2 // <-- change to 1, 2, or 3 before each upload
#endif

// ===========================================================================
// 2.  ACTIVE/PASSIVE GATEWAY MAC ADDRESSES
// ===========================================================================
// Both are the STATION MACs printed by each gateway at boot:
//     [GW][MAC] this gateway's MAC = AA:BB:CC:DD:EE:FF
// GATEWAY_MAC        = Gateway 1 (preferred primary).
// BACKUP_GATEWAY_MAC = Gateway 2 (standby).
// Nodes send telemetry and command results to both; only the active gateway
// forwards telemetry/control traffic to Flask.
//
// Format: exactly "AA:BB:CC:DD:EE:FF" (colons, 17 characters).
// Placeholder "00:00:00:00:00:00" means "not configured". It is REJECTED --
// never replaced by a guessed value.
//
// GATEWAY_MAC below is the G1 MAC observed in the Serial Monitor during the
// first bring-up test. Re-verify it against YOUR board before relying on it.
// BACKUP_GATEWAY_MAC is intentionally still the placeholder: the real G2 MAC
// has not been provided. Flash Gateway 2, read its MAC from its Serial Monitor
// ("[GW][MAC] this gateway's MAC = ..."), and type it here.
#define GATEWAY_MAC          "00:00:00:00:00:00"
#define BACKUP_GATEWAY_MAC   "00:00:00:00:00:00"

// Primary-only diagnostic mode.
//   true  : if BACKUP_GATEWAY_MAC is the 00:..:00 placeholder the node still
//           starts and talks to G1 only. It prints a loud
//           "PRIMARY-ONLY MODE -- FAILOVER NOT OPERATIONAL" banner at boot
//           and every 30 s. Use this ONLY while G2 is not available yet.
//   false : the node refuses to start unless BOTH gateway MACs are valid
//           (production setting).
// A MALFORMED backup MAC (typo) is always fatal in either mode.
#define ALLOW_PRIMARY_ONLY_MODE   true

// ===========================================================================
// 3.  WI-FI CREDENTIALS  (the same network the gateway joins)
// ===========================================================================
// These are used to bring up the Wi-Fi STA interface so that the ESP-NOW
// radio ends up on the same channel as the gateway. The shop nodes do NOT
// make HTTP requests -- only the gateway does.
//
// INTEGRATION FIX (2026-10-10): credentials moved to a LOCAL secrets file.
// Copy WifiSecrets.h.example to WifiSecrets.h (same folder as this file) and
// edit it with the real SSID/password. WifiSecrets.h is excluded by
// .gitignore and must never be committed or printed. When it is absent the
// sketch still compiles (a compile-time message is shown) but Wi-Fi is NOT
// attempted and the node prints a clear diagnostic and uses the fallback
// channel (ESPNOW_FALLBACK_CHANNEL, section 11).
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
  #pragma message("ShopNode: WifiSecrets.h not found -- Wi-Fi will NOT be attempted (copy WifiSecrets.h.example)")
#endif

// ===========================================================================
// 4.  GPIO PIN ASSIGNMENTS  (ESP32-S3 Dev Module)
// ===========================================================================
// Sources: SENSORS.docx as cited in Alaa's implementation document.
// IR2 pin is a documented gap (see DECISION_LOG.md, GAP-IR2) and must be
// confirmed against the physical wiring before deployment.
//
// All sensors use 3.3 V logic for digital I/O. The ACS712 and MQ-135 modules
// are 5 V-powered and their analog outputs MUST pass through an external
// voltage divider so the ESP32 ADC pin never sees more than ~3.3 V.
// (See docs/DECISION_LOG.md, GAP-ADC.)

// Sensor pins aligned with the supplied hardware test sketch.
// DHT11 data -> GPIO4
#define DHT_PIN           4
#define DHT_TYPE          DHT11

// IR obstacle sensors: ENTRY=GPIO12, EXIT=GPIO13 (active LOW).
#define IR1_PIN           12
#define IR2_PIN           13

// ACS712 current sensor (analog, via voltage divider)
// ADC1_CH0 on the ESP32-S3 corresponds to GPIO1.
#define ACS712_PIN        1     // GPIO1, ADC1_CH0

// MQ-135 air-quality sensor (analog, via voltage divider). Shop 1 only.
// ADC1_CH1 on the ESP32-S3 corresponds to GPIO2.
#define MQ135_PIN         2     // GPIO2, ADC1_CH1  (Shop 1 only)

// ===========================================================================
// 5.  SENSOR SAMPLING INTERVALS  (Hesham §4, §8)
// ===========================================================================
#define DHT_SAMPLE_INTERVAL_MS     2000UL    // DHT11 sampling interval
#define ACS712_SAMPLE_INTERVAL_MS  1500UL    // sample-and-average window
#define MQ135_SAMPLE_INTERVAL_MS   5000UL    // 5 s; warm-up still required
#define MQ135_WARMUP_MS           180000UL  // 3 min after each power-up; keep MQ-135 null during warm-up
#define IR_POLL_INTERVAL_MS         20UL      // continuous polling every 20 ms

// ===========================================================================
// 6.  IR STATE MACHINE  (Hesham §4.2)
// ===========================================================================
// Per-sensor debounce aligned with the supplied sensor test sketch.
#define IR_DEBOUNCE_MS              300
// Discard an incomplete sequence if the second sensor has not triggered
// within this timeout (Hesham §4.2: 2..3 s).
#define IR_INCOMPLETE_TIMEOUT_MS    2500
// Treat two triggers within this window as ambiguous simultaneous detection.
#define IR_SIMULTANEOUS_WINDOW_MS   80

// ===========================================================================
// 7.  TRANSMISSION SCHEDULE  (Hesham §7)
// ===========================================================================
#define TX_INTERVAL_MS              20000UL   // 20 s baseline (independent of ACK/retry timing)
// Optional per-shop stagger offset (ms). Per Hesham §7.3.
#if SHOP_ID == 1
  #define TX_STAGGER_OFFSET_MS      0UL
#elif SHOP_ID == 2
  #define TX_STAGGER_OFFSET_MS      100UL
#elif SHOP_ID == 3
  #define TX_STAGGER_OFFSET_MS      200UL
#else
  #define TX_STAGGER_OFFSET_MS      0UL
#endif

// ===========================================================================
// 8.  ACS712 FIXED CALIBRATION
// ===========================================================================
// Installed sensor: ACS712-20A (nominal sensitivity = 100 mV/A).
// These are fixed NO-LOAD raw ADC baselines measured separately on each
// physical shop board. They are ADC counts, NOT millivolts.
// Keep each value attached to its own SHOP_ID; do not copy between boards.
#if SHOP_ID == 1
  #define ACS712_ZERO_RAW_ADC                 1948.4f
#elif SHOP_ID == 2
  #define ACS712_ZERO_RAW_ADC                 1980.6f
#elif SHOP_ID == 3
  #define ACS712_ZERO_RAW_ADC                 1918.6f
#else
  #error "SHOP_ID must be 1, 2, or 3 for ACS712 fixed calibration"
#endif

#define ACS712_VARIANT_SENSITIVITY_MV_PER_A   100.0f  // ACS712-20A
#define ACS712_SAMPLES_PER_READING             64     // average raw ADC samples
#define ACS712_SAMPLE_DELAY_MS                  1
// Shop 3: lower deadband to retain current readings at reduced fan output.
#if SHOP_ID == 3
  #define ACS712_DEADBAND_A                      0.01f
#else
  #define ACS712_DEADBAND_A                      0.05f
#endif
// Divider: ACS712 OUT -> 10k -> ADC junction -> 20k -> GND.
// The ADC sees 2/3 of the sensor output; divide the ADC voltage delta by this.
#define ACS712_DIVIDER_RATIO                  0.6667f
// Raw-count conversion uses the same 12-bit ADC reference declared in §10.
// This is nominal scaling; board-level physical accuracy still needs a known-load check.
#define ACS712_RAW_RAIL_LOW                    10
#define ACS712_RAW_RAIL_HIGH                 4080

// ===========================================================================
// 9.  NOMINAL DC LOAD VOLTAGE  (Hesham §4.4, D-15; Smart Logic 2026-10-21)
// ===========================================================================
// Power calculation: power_w = voltage * current.
// BINDING OWNER DECISION (master prompt §6.2): the node supply bus is a
// CONSTANT 5.0 V for this project -> P_node_W = 5.0 * I_node_A. The voltage
// measured by the ACS712 analog path is the sensor's output after the divider,
// never the supply bus. Do not change this without a documented owner decision.
#define NOMINAL_DC_VOLTAGE_V   5.0f     // fixed node bus (owner §6.2)

// ===========================================================================
// 10.  ADC REFERENCE
// ===========================================================================
// ESP32 ADC default reference is ~3.3 V (the ESP32-S3 VDDA). 12-bit ADC
// gives 0..4095 across 0..3.3 V (approximately; linearity is poor near
// the rails).
#define ADC_RESOLUTION_BITS    12
#define ADC_MAX_VALUE          4095
#define ADC_VREF_V             3.3f

// ===========================================================================
// 11.  ESP-NOW + WI-FI RADIO SETTINGS
// ===========================================================================
// Wi-Fi mode for ESP-NOW is WIFI_STA on both shop node and gateway.
// The shop node does NOT need to associate with an AP for ESP-NOW to work
// in principle, but keeping it associated to the same AP as the gateway
// is the easiest way to force all peers onto the same radio channel
// (required by D-17). The node will retry Wi-Fi association but will NOT
// block ESP-NOW if association fails -- ESP-NOW works peer-to-peer
// regardless of Wi-Fi association state.
#define WIFI_CONNECT_TIMEOUT_MS    15000UL   // hidden SSID needs a full all-channel directed scan
#define WIFI_RETRY_INTERVAL_MS     60000UL   // background re-association period while not associated
// Optional: set to the AP's 2.4 GHz channel (1..13) to speed up / stabilise a
// hidden-SSID connection. 0 = scan all channels (default).
#define WIFI_CHANNEL_HINT          0
// Channel used ONLY while NOT associated. MUST be identical in GatewayConfig.h
// and NodeConfig.h. When associated, the radio follows the AP's real channel.
// IMPORTANT: if the gateway ASSOCIATES (its log prints "CONNECTED channel=N")
// but this node does not, the node sits on this fallback channel and the two
// will NOT hear each other unless N == this value. Set it to the channel N the
// gateway reports (see docs/CONFIGURATION.md section 6).
#define ESPNOW_FALLBACK_CHANNEL    1

// ===========================================================================
// 12.  ACK / RETRY TIMING  (independent parameters)
// ===========================================================================
// Telemetry cadence (TX_INTERVAL_MS, section 7), ACK timeout and retry count
// are SEPARATE knobs. PacketContract.h picks these up automatically.
//
// NODE_ACK_TIMEOUT_MS : how long to wait for the application-level ACK after
//                       each (re)transmission before retrying.
// NODE_ACK_MAX_RETRIES: ADDITIONAL retransmissions after the first attempt
//                       (3 => 1 initial + 3 retries = 4 attempts, same seq#).
//
// Constraint (checked with static_assert in ShopNode.ino): the whole retry
// cycle, (1 + retries) * timeout = 12 s with the defaults, must be shorter
// than TX_INTERVAL_MS so a new packet never starts while one is pending.
#define NODE_ACK_TIMEOUT_MS         3000UL
#define NODE_ACK_MAX_RETRIES        3

// The backup-gateway (G2) copy of every frame is sent this long AFTER the G1
// copy. Reason: a node transmitting to an absent/unreachable G2 keeps its radio
// busy (MAC-level retries) and cannot hear G1's application ACK meanwhile.
// Giving G1's ACK a quiet radio first removes that self-inflicted loss.
#define NODE_BACKUP_SEND_DELAY_MS   150UL
// Max wait for the ESP-NOW send callback before the next frame is released.
#define NODE_RADIO_SEND_TIMEOUT_MS  300UL

// ===========================================================================
// 13.  FAN CONFIGURATION  (D-16)
// ===========================================================================
// 13.  FAN CONTROL  (D-16, master prompt §4)
// ===========================================================================
// Each shop node drives a DC fan via a MOSFET + PWM. The fan's positive
// supply comes from a separate DC source matched to the fan's rated
// voltage. The ESP32 GPIO drives the MOSFET gate ONLY -- it does NOT
// supply the fan's current. See FanController.h and
// docs/HARDWARE_SETUP_GUIDE.md for wiring requirements.
//
// FAN_GATE_PIN: the GPIO connected to the MOSFET gate (through a 220 ohm
//   series resistor). PLACEHOLDER = GPIO7. Confirm against the actual
//   wiring before applying any non-zero PWM. Avoid strapping pins
//   (GPIO0, GPIO45, GPIO46) and USB pins (GPIO19, GPIO20).
#define FAN_GATE_PIN              7     // PLACEHOLDER -- confirm on hardware

// LEDC PWM configuration (Arduino-ESP32 v3.x API: ledcAttach/ledcWrite).
// 25 kHz is the standard PC-fan PWM frequency (per Intel spec); low-voltage
// brushed DC fans generally tolerate 12-25 kHz. Brushless fans may also
// accept a lower PWM frequency (e.g., 1 kHz) -- verify on the actual fan.
#define FAN_PWM_FREQ_HZ           25000UL
#define FAN_PWM_RESOLUTION_BITS   10     // 0..1023 duty range (10 bits)

// Fan-level -> PWM duty cycle mapping. Values are raw LEDC counts
// (0..1023 for the configured 10-bit resolution):
//   0 = OFF    -> 0       (0%)
//   1 = MEDIUM -> 675     (~66%)
//   2 = HIGH   -> 1023    (100%)
//
// THESE ARE PLACEHOLDERS. Verify the actual fan's behavior on hardware.
#define FAN_DUTY_OFF              0
#define FAN_DUTY_MEDIUM           675     // ~66% of 1023
#define FAN_DUTY_HIGH             1023    // 100%

// Shop 1 and Shop 3 use the same small fan and need extra starting torque
// when commanded from OFF directly to MEDIUM. Briefly apply HIGH, then
// return to the normal MEDIUM duty without blocking the main loop.
// Shop 2 is intentionally unchanged.
#if (SHOP_ID == 1) || (SHOP_ID == 3)
  #define FAN_MEDIUM_STARTUP_BOOST_ENABLED  true
#else
  #define FAN_MEDIUM_STARTUP_BOOST_ENABLED  false
#endif
#define FAN_MEDIUM_STARTUP_BOOST_DUTY       FAN_DUTY_HIGH
#define FAN_MEDIUM_STARTUP_BOOST_MS         600UL

// Fan installed on this shop?
// Default true on all shops -- but only meaningful if the actual hardware
// has a fan wired. If a particular shop has no fan, set this to false and
// the firmware will refuse commands with error=HARDWARE_NOT_READY.
#define FAN_INSTALLED             true

// ===========================================================================
// 14.  TIME-SYNC  (D-03)
// ===========================================================================
// The node boots without a battery-backed RTC. It waits for the gateway to
// send a TIME_SYNC message (gateway pushes it on boot and every 60 s).
// Until synchronized, the node sends timestamp = 0 to signal "clock not yet
// synchronized", as documented in DECISION_LOG.md (D-03) and accepted by
// the gateway (see PacketContract.h validatePacket()).
#define TIME_SYNC_RETRY_INTERVAL_MS    60000UL
#define TIMESTAMP_UNSIGNALED_VALUE     0U

// ===========================================================================
// 15.  SERIAL MONITOR
// ===========================================================================
#define SERIAL_BAUD_RATE   115200

// ===========================================================================
// 16.  CONTROL-PLANE: duplicate-command retention (master prompt §6)
// ===========================================================================
// Bounded ring of recently-executed command_ids, so duplicate CMD packets
// (e.g., from gateway retries after a lost CMD_RESULT) do not re-execute.
// RAM-only; lost on node reboot (documented limitation).
#define NODE_COMMAND_DEDUP_WINDOW    16

// ===========================================================================
// 17.  FAN CONTROL AUTHORITY
// ===========================================================================
// This firmware contains NO local automatic fan policy. IR customer counts
// and all other sensor values are measured and reported as telemetry only.
// The node changes fan level only when it receives a valid SET_FAN_LEVEL
// command from the Central Gateway. FanController::begin() sets OFF at boot
// as a safe initialization state.

#endif  // WSN_NODE_CONFIG_H
