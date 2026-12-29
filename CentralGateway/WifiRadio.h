/*
 * WifiRadio.h  --  Shared Wi-Fi bring-up + ESP-NOW radio helpers.
 *
 * IDENTICAL copy lives in ShopNode/ and CentralGateway/ (each Arduino sketch
 * folder must be self-contained). Keep the two copies byte-for-byte equal.
 *
 * Target: Arduino-ESP32 Core 3.3.x (ESP-IDF 5.5), ESP32-S3.
 *
 * What this file fixes (see docs/FIRMWARE_FIX_REPORT.md):
 *   - Hidden-SSID association with proper diagnostics (disconnect reason
 *     codes), a bounded timeout, and no false "connected" reports.
 *   - Station MAC read AFTER Wi-Fi is started, with eFuse fallback and
 *     validation (never silently accepts 00:00:00:00:00:00).
 *   - Wi-Fi modem power-save disabled (STA power-save drops ESP-NOW frames).
 *   - ESP-NOW channel consistency: the radio follows the AP channel when
 *     associated; when NOT associated the radio is pinned to an explicit
 *     fallback channel and the device says so loudly.
 *   - Non-blocking re-association attempts from the main loop.
 *
 * Required macros (defined by NodeConfig.h / GatewayConfig.h):
 *   WIFI_SSID, WIFI_PASSWORD, WSN_WIFI_SECRETS_PRESENT (0/1),
 *   WIFI_CONNECT_TIMEOUT_MS
 * Optional macros (defaults below):
 *   WIFI_CHANNEL_HINT, WIFI_RETRY_INTERVAL_MS, ESPNOW_FALLBACK_CHANNEL,
 *   WIFI_MIN_AUTH_MODE,
 *   WIFI_BSSID  (optional, in WifiSecrets.h: the hidden AP's MAC "AA:BB:..").
 *               When set, WiFi.begin(ssid, pass, channel, bssid) is used,
 *               which is the fastest/most reliable way to join a hidden AP.
 *
 * HIDDEN SSID NOTE: Arduino-ESP32 core 3.x WiFi.begin() has NO "hidden" flag.
 * A hidden network is joined by SSID: the driver does a directed scan for the
 * configured name. This file therefore (a) scans ALL channels, (b) accepts
 * WPA..WPA3 and (c) optionally pins channel/BSSID. This was NOT compiled or
 * run against real hardware by the author of this change; verify per
 * docs/TESTING_CHECKLIST.md stage 4.
 *
 * The SSID and password are NEVER printed (the SSID is a hidden network).
 */
#pragma once
#ifndef WSN_WIFI_RADIO_H
#define WSN_WIFI_RADIO_H

#include <Arduino.h>
#include <WiFi.h>
#include <esp_wifi.h>
#include <esp_mac.h>
#include "WsnMac.h"

#ifndef WIFI_CHANNEL_HINT
  #define WIFI_CHANNEL_HINT          0       // 0 = scan all channels (needed for hidden SSID)
#endif
#ifndef WIFI_RETRY_INTERVAL_MS
  #define WIFI_RETRY_INTERVAL_MS     60000UL // between background re-association attempts
#endif
#ifndef ESPNOW_FALLBACK_CHANNEL
  #define ESPNOW_FALLBACK_CHANNEL    1       // used ONLY while NOT associated; must match on all boards
#endif
#ifndef WIFI_MIN_AUTH_MODE
  #define WIFI_MIN_AUTH_MODE         WIFI_AUTH_WPA_PSK   // accept WPA/WPA2/WPA3 APs
#endif

// ---------------------------------------------------------------------------
// State (single translation unit; header-only by design)
// ---------------------------------------------------------------------------
static volatile uint8_t  g_wsn_last_disc_reason = 0;    // last STA disconnect reason (event task writes)
static volatile bool     g_wsn_disc_seen        = false;
static bool              g_wsn_attempt_active   = false;
static uint32_t          g_wsn_attempt_start_ms = 0;
static uint32_t          g_wsn_last_attempt_ms  = 0;
static bool              g_wsn_was_connected    = false;
static bool              g_wsn_fallback_pinned  = false;
static int               g_wsn_last_channel     = -1;
static const char*       g_wsn_tag              = "WSN";

// ---------------------------------------------------------------------------
// Diagnostics helpers
// ---------------------------------------------------------------------------
inline const char* wsnWlStatusText(wl_status_t s) {
    switch (s) {
        case WL_NO_SHIELD:       return "NO_SHIELD";
        case WL_IDLE_STATUS:     return "IDLE";
        case WL_NO_SSID_AVAIL:   return "NO_SSID_AVAIL (AP not found)";
        case WL_SCAN_COMPLETED:  return "SCAN_COMPLETED";
        case WL_CONNECTED:       return "CONNECTED";
        case WL_CONNECT_FAILED:  return "CONNECT_FAILED (auth/handshake)";
        case WL_CONNECTION_LOST: return "CONNECTION_LOST";
        case WL_DISCONNECTED:    return "DISCONNECTED";
        default:                 return "UNKNOWN";
    }
}

// Numeric ESP-IDF wifi_err_reason_t values (kept numeric so this compiles on
// any 3.x core regardless of which WIFI_REASON_* names are exported).
inline const char* wsnDisconnectReasonText(uint8_t r) {
    switch (r) {
        case 0:   return "none recorded";
        case 2:   return "AUTH_EXPIRE";
        case 8:   return "ASSOC_LEAVE (AP disconnected us)";
        case 15:  return "4WAY_HANDSHAKE_TIMEOUT (wrong password or WPA mismatch)";
        case 200: return "BEACON_TIMEOUT";
        case 201: return "NO_AP_FOUND (SSID not seen: wrong name/case, out of range, or AP is 5 GHz-only)";
        case 202: return "AUTH_FAIL (wrong password / security mode)";
        case 203: return "ASSOC_FAIL";
        case 204: return "HANDSHAKE_TIMEOUT (wrong password?)";
        case 205: return "CONNECTION_FAIL";
        case 210: return "NO_AP_FOUND_W_COMPATIBLE_SECURITY (AP found but security not accepted)";
        case 211: return "NO_AP_FOUND_IN_AUTHMODE_THRESHOLD (AP security below WIFI_MIN_AUTH_MODE)";
        case 212: return "NO_AP_FOUND_IN_RSSI_THRESHOLD (signal too weak)";
        default:  return "other (see esp_wifi_types_generic.h wifi_err_reason_t)";
    }
}

static void wsnOnWifiEvent(arduino_event_id_t event, arduino_event_info_t info) {
    if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
        g_wsn_last_disc_reason = info.wifi_sta_disconnected.reason;
        g_wsn_disc_seen = true;
    }
}

inline bool wsnSecretsConfigured() {
    if (!WSN_WIFI_SECRETS_PRESENT) return false;
    if (strlen(WIFI_SSID) == 0) return false;
    if (strcmp(WIFI_SSID, "REPLACE_ME_SSID") == 0) return false;
    if (strcmp(WIFI_PASSWORD, "REPLACE_ME_PASSWORD") == 0) return false;
    return true;
}

inline void wsnPrintSecretsDiagnostic(const char* tag) {
    if (!WSN_WIFI_SECRETS_PRESENT) {
        Serial.printf("[%s][WIFI] WifiSecrets.h NOT FOUND next to the .ino file.\n", tag);
        Serial.printf("[%s][WIFI]   -> copy WifiSecrets.h.example to WifiSecrets.h in this sketch folder and edit it,\n", tag);
        Serial.printf("[%s][WIFI]      then re-upload (WifiSecrets.h is read at COMPILE time).\n", tag);
    } else {
        Serial.printf("[%s][WIFI] WifiSecrets.h found but WIFI_SSID/WIFI_PASSWORD are still REPLACE_ME placeholders or empty.\n", tag);
    }
    Serial.printf("[%s][WIFI] Wi-Fi NOT attempted. ESP-NOW will use fallback channel %d.\n",
                  tag, (int)ESPNOW_FALLBACK_CHANNEL);
}

// ---------------------------------------------------------------------------
// Channel / power-save
// ---------------------------------------------------------------------------
inline int wsnCurrentChannel() {
    uint8_t primary = 0;
    wifi_second_chan_t secondary;
    if (esp_wifi_get_channel(&primary, &secondary) == ESP_OK) return (int)primary;
    return -1;
}

// ESP-NOW frames are lost while the STA radio is in modem sleep, so keep the
// radio awake. Safe to call repeatedly.
inline void wsnDisablePowerSave() {
    WiFi.setSleep(false);
    esp_wifi_set_ps(WIFI_PS_NONE);
}

// While NOT associated, stop the STA from channel-hopping (scanning) and pin
// the radio to the fallback channel so ESP-NOW has a defined, loggable channel.
inline void wsnPinFallbackChannel(const char* tag) {
    WiFi.setAutoReconnect(false);
    WiFi.disconnect(false, false);          // stop scanning; keep Wi-Fi driver on
    delay(50);
    esp_err_t e = esp_wifi_set_channel((uint8_t)ESPNOW_FALLBACK_CHANNEL, WIFI_SECOND_CHAN_NONE);
    g_wsn_fallback_pinned = (e == ESP_OK);
    if (e == ESP_OK) {
        Serial.printf("[%s][WIFI] NOT associated -> radio pinned to FALLBACK channel %d (actual=%d).\n",
                      tag, (int)ESPNOW_FALLBACK_CHANNEL, wsnCurrentChannel());
        Serial.printf("[%s][WIFI] WARNING: ESP-NOW only works with peers on this same channel.\n", tag);
    } else {
        Serial.printf("[%s][WIFI] ERROR: esp_wifi_set_channel(%d) failed err=%d (actual channel=%d)\n",
                      tag, (int)ESPNOW_FALLBACK_CHANNEL, (int)e, wsnCurrentChannel());
    }
}

// ---------------------------------------------------------------------------
// MAC
// ---------------------------------------------------------------------------
// Reads THIS board's Wi-Fi STATION MAC (the address ESP-NOW peers must use).
// Call after WiFi.mode(WIFI_STA). Falls back to the eFuse base-MAC derivation
// (esp_read_mac(ESP_MAC_WIFI_STA)), which does not require the driver.
inline bool wsnReadStaMac(uint8_t out[6], const char* tag) {
    uint8_t m[6] = {0};
    esp_err_t e = esp_wifi_get_mac(WIFI_IF_STA, m);
    if (e == ESP_OK && wsnMacIsValidUnicast(m)) {
        memcpy(out, m, 6);
        return true;
    }
    Serial.printf("[%s][MAC] esp_wifi_get_mac(STA) err=%d value invalid -- falling back to eFuse read\n",
                  tag, (int)e);
    memset(m, 0, sizeof(m));
    e = esp_read_mac(m, ESP_MAC_WIFI_STA);
    if (e == ESP_OK && wsnMacIsValidUnicast(m)) {
        memcpy(out, m, 6);
        return true;
    }
    Serial.printf("[%s][MAC] ERROR: could not read a valid station MAC (esp_read_mac err=%d).\n", tag, (int)e);
    return false;
}

// ---------------------------------------------------------------------------
// Wi-Fi bring-up
// ---------------------------------------------------------------------------
// Single place that calls WiFi.begin() (used by the blocking connect and by the
// background re-association) so the two can never diverge.
inline void wsnWifiBegin() {
#ifdef WIFI_BSSID
    static uint8_t bssid[6];
    if (wsnParseMac(WIFI_BSSID, bssid) == WSN_MAC_OK) {
        WiFi.begin(WIFI_SSID, WIFI_PASSWORD, (int32_t)WIFI_CHANNEL_HINT, bssid);
        return;
    }
    Serial.println(F("[WIFI] WIFI_BSSID in WifiSecrets.h is malformed -- ignored, using SSID-only directed scan"));
#endif
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD, (int32_t)WIFI_CHANNEL_HINT);
}

// Step 1: put the driver in STA mode with the right options. No association.
inline void wsnWifiInit(const char* tag) {
    g_wsn_tag = tag;
    WiFi.persistent(false);                         // do not wear flash / reuse stale creds
    WiFi.onEvent(wsnOnWifiEvent, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    // Hidden SSID: there is no "hidden" flag in WiFi.begin(). The IDF performs
    // a DIRECTED scan (probe request carrying the SSID) for the configured
    // name, so the SSID must match exactly (case-sensitive). Scanning ALL
    // channels (instead of stopping at the first hit) and accepting WPA..WPA3
    // makes that reliable.
    WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
    WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);
    WiFi.setMinSecurity(WIFI_MIN_AUTH_MODE);
    wsnDisablePowerSave();
}

// Step 2: associate. Blocks up to timeout_ms. Returns true ONLY if
// WiFi.status()==WL_CONNECTED and an IP was obtained.
inline bool wsnWifiConnectBlocking(const char* tag, uint32_t timeout_ms) {
    if (!wsnSecretsConfigured()) {
        wsnPrintSecretsDiagnostic(tag);
        return false;
    }
    Serial.printf("[%s][WIFI] connecting to hidden/configured SSID (%u chars, password not shown), timeout %lu ms, channel hint %d\n",
                  tag, (unsigned)strlen(WIFI_SSID), (unsigned long)timeout_ms, (int)WIFI_CHANNEL_HINT);
    g_wsn_disc_seen = false;
    g_wsn_last_disc_reason = 0;
    wsnWifiBegin();

    uint32_t t0 = millis();
    uint32_t last_dot = 0;
    while (WiFi.status() != WL_CONNECTED && (millis() - t0) < timeout_ms) {
        delay(100);
        if (millis() - last_dot >= 1000) { Serial.print('.'); last_dot = millis(); }
    }
    Serial.println();

    if (WiFi.status() == WL_CONNECTED) {
        wsnDisablePowerSave();
        g_wsn_was_connected = true;
        g_wsn_fallback_pinned = false;
        g_wsn_last_channel = wsnCurrentChannel();
        Serial.printf("[%s][WIFI] CONNECTED  channel=%d  rssi=%d dBm  IP=%s\n",
                      tag, g_wsn_last_channel, (int)WiFi.RSSI(), WiFi.localIP().toString().c_str());
        return true;
    }

    wl_status_t st = WiFi.status();
    Serial.printf("[%s][WIFI] association FAILED after %lu ms. status=%d (%s)\n",
                  tag, (unsigned long)(millis() - t0), (int)st, wsnWlStatusText(st));
    if (g_wsn_disc_seen) {
        Serial.printf("[%s][WIFI]   last disconnect reason=%u: %s\n",
                      tag, (unsigned)g_wsn_last_disc_reason, wsnDisconnectReasonText(g_wsn_last_disc_reason));
    } else {
        Serial.printf("[%s][WIFI]   no disconnect event recorded (AP never answered the directed scan).\n", tag);
    }
    Serial.printf("[%s][WIFI]   checklist: SSID exact & case-sensitive; password correct; AP is 2.4 GHz (ESP32-S3 cannot use 5 GHz);\n", tag);
    Serial.printf("[%s][WIFI]              AP within range; AP security WPA/WPA2/WPA3 (not WEP/enterprise); try WIFI_CHANNEL_HINT.\n", tag);
    return false;
}

// Step 3 (call once after step 2, and before esp_now_init()): decide the radio
// channel. Associated -> channel follows the AP. Not associated -> pin the
// explicit fallback channel.
inline void wsnSettleRadioChannel(const char* tag, bool associated) {
    if (associated) {
        Serial.printf("[%s][WIFI] ESP-NOW will use the AP channel: %d\n", tag, wsnCurrentChannel());
    } else {
        wsnPinFallbackChannel(tag);
        g_wsn_last_attempt_ms = millis();
    }
}

inline bool wsnWifiIsConnected() { return WiFi.status() == WL_CONNECTED; }

// ---------------------------------------------------------------------------
// Non-blocking maintenance; call from loop() every iteration (cheap).
// Handles: link loss, background re-association, channel-change logging,
// power-save re-assertion. Never blocks.
// ---------------------------------------------------------------------------
// allow_new_attempt=false defers STARTING a background re-association scan
// (the scan hops channels and would corrupt an in-flight ESP-NOW exchange). The
// node passes false while a telemetry packet is pending.
inline void wsnWifiTick(const char* tag, uint32_t now_ms, bool allow_new_attempt = true) {
    bool connected = (WiFi.status() == WL_CONNECTED);

    if (connected) {
        if (!g_wsn_was_connected || g_wsn_attempt_active) {
            wsnDisablePowerSave();
            WiFi.setAutoReconnect(true);
            g_wsn_attempt_active = false;
            g_wsn_fallback_pinned = false;
            g_wsn_was_connected = true;
            g_wsn_last_channel = wsnCurrentChannel();
            Serial.printf("[%s][WIFI] (re)CONNECTED  channel=%d  rssi=%d dBm  IP=%s\n",
                          tag, g_wsn_last_channel, (int)WiFi.RSSI(), WiFi.localIP().toString().c_str());
        } else {
            int ch = wsnCurrentChannel();
            if (ch != g_wsn_last_channel) {
                Serial.printf("[%s][WIFI] AP channel changed %d -> %d (ESP-NOW follows; peers must follow too)\n",
                              tag, g_wsn_last_channel, ch);
                g_wsn_last_channel = ch;
            }
        }
        return;
    }

    // ---- not connected ----
    if (g_wsn_was_connected) {
        g_wsn_was_connected = false;
        g_wsn_attempt_active = true;                 // driver auto-reconnect is trying
        g_wsn_attempt_start_ms = now_ms;
        Serial.printf("[%s][WIFI] LINK LOST (reason=%u: %s) -- auto-reconnect in progress\n",
                      tag, (unsigned)g_wsn_last_disc_reason, wsnDisconnectReasonText(g_wsn_last_disc_reason));
        return;
    }

    if (g_wsn_attempt_active) {
        if ((now_ms - g_wsn_attempt_start_ms) >= WIFI_CONNECT_TIMEOUT_MS) {
            g_wsn_attempt_active = false;
            g_wsn_last_attempt_ms = now_ms;
            Serial.printf("[%s][WIFI] re-association timed out (status=%s, last reason=%u: %s)\n",
                          tag, wsnWlStatusText(WiFi.status()), (unsigned)g_wsn_last_disc_reason,
                          wsnDisconnectReasonText(g_wsn_last_disc_reason));
            wsnPinFallbackChannel(tag);
        }
        return;
    }

    if (allow_new_attempt && wsnSecretsConfigured() &&
        (now_ms - g_wsn_last_attempt_ms) >= WIFI_RETRY_INTERVAL_MS) {
        g_wsn_last_attempt_ms = now_ms;
        g_wsn_attempt_active = true;
        g_wsn_attempt_start_ms = now_ms;
        g_wsn_disc_seen = false;
        Serial.printf("[%s][WIFI] background re-association attempt (ESP-NOW may glitch while scanning)\n", tag);
        WiFi.setAutoReconnect(true);
        wsnWifiBegin();
    }
}

#endif  // WSN_WIFI_RADIO_H
