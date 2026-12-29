/*
 * WsnMac.h  --  Pure (hardware-independent) MAC-address helpers.
 *
 * IDENTICAL copy lives in ShopNode/ and CentralGateway/ (each Arduino sketch
 * folder must be self-contained). Keep the two copies byte-for-byte equal.
 *
 * Nothing in here touches Wi-Fi or Arduino APIs, so it can be unit-tested on
 * a PC with g++ (see scripts/test_wsn_mac.cpp).
 */
#pragma once
#ifndef WSN_MAC_H
#define WSN_MAC_H

#include <stdint.h>
#include <stddef.h>
#include <string.h>

enum WsnMacStatus : uint8_t {
    WSN_MAC_OK = 0,
    WSN_MAC_NULL,              // NULL pointer
    WSN_MAC_BAD_FORMAT,        // not exactly "AA:BB:CC:DD:EE:FF"
    WSN_MAC_PLACEHOLDER_ZERO,  // 00:00:00:00:00:00  (unset placeholder)
    WSN_MAC_BROADCAST,         // FF:FF:FF:FF:FF:FF
    WSN_MAC_MULTICAST          // group bit set (first octet is odd)
};

inline const char* wsnMacStatusText(WsnMacStatus s) {
    switch (s) {
        case WSN_MAC_OK:               return "ok";
        case WSN_MAC_NULL:             return "null string";
        case WSN_MAC_BAD_FORMAT:       return "bad format (expected AA:BB:CC:DD:EE:FF)";
        case WSN_MAC_PLACEHOLDER_ZERO: return "placeholder 00:00:00:00:00:00 (not configured)";
        case WSN_MAC_BROADCAST:        return "broadcast address FF:FF:FF:FF:FF:FF is not a device MAC";
        case WSN_MAC_MULTICAST:        return "multicast address (first octet must be even)";
    }
    return "unknown";
}

inline bool wsnMacIsZero(const uint8_t m[6]) {
    for (int i = 0; i < 6; i++) if (m[i] != 0) return false;
    return true;
}

inline bool wsnMacIsBroadcast(const uint8_t m[6]) {
    for (int i = 0; i < 6; i++) if (m[i] != 0xFF) return false;
    return true;
}

// A usable device (unicast) MAC: not all-zero, not broadcast, group bit clear.
inline bool wsnMacIsValidUnicast(const uint8_t m[6]) {
    if (!m) return false;
    if (wsnMacIsZero(m) || wsnMacIsBroadcast(m)) return false;
    if (m[0] & 0x01) return false;
    return true;
}

inline int wsnHexNibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

// Strict parser: exactly 17 characters "AA:BB:CC:DD:EE:FF" (case-insensitive).
// Unlike sscanf("%x:..."), this rejects trailing garbage, short groups,
// "0x" prefixes, whitespace, and over-long groups. `out` is only written on
// WSN_MAC_OK.
inline WsnMacStatus wsnParseMac(const char* s, uint8_t out[6]) {
    if (!s) return WSN_MAC_NULL;
    if (strlen(s) != 17) return WSN_MAC_BAD_FORMAT;
    uint8_t tmp[6];
    for (int i = 0; i < 6; i++) {
        int hi = wsnHexNibble(s[i * 3]);
        int lo = wsnHexNibble(s[i * 3 + 1]);
        if (hi < 0 || lo < 0) return WSN_MAC_BAD_FORMAT;
        if (i < 5 && s[i * 3 + 2] != ':') return WSN_MAC_BAD_FORMAT;
        tmp[i] = (uint8_t)((hi << 4) | lo);
    }
    if (wsnMacIsZero(tmp))      return WSN_MAC_PLACEHOLDER_ZERO;
    if (wsnMacIsBroadcast(tmp)) return WSN_MAC_BROADCAST;
    if (tmp[0] & 0x01)          return WSN_MAC_MULTICAST;
    memcpy(out, tmp, 6);
    return WSN_MAC_OK;
}

// buf must hold at least 18 bytes. Always upper-case "AA:BB:CC:DD:EE:FF".
inline void wsnMacFormat(const uint8_t m[6], char* buf, size_t buflen) {
    static const char* H = "0123456789ABCDEF";
    if (!buf || buflen < 18) { if (buf && buflen) buf[0] = 0; return; }
    for (int i = 0; i < 6; i++) {
        buf[i * 3]     = H[m[i] >> 4];
        buf[i * 3 + 1] = H[m[i] & 0x0F];
        buf[i * 3 + 2] = (i < 5) ? ':' : '\0';
    }
}

#endif  // WSN_MAC_H
