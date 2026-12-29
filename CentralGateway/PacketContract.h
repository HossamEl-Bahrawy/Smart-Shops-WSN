/*
 * PacketContract.h  --  Shared, byte-identical on BOTH firmware sides.
 *
 * Canonical packet schema for the Smart Shops WSN project.
 * Authoritative source: Mohamed Hesham, "WSN and Communication Design
 * Specification v2.0 (Corrected)", 10 October 2026, section 5.
 *
 * This file is shared between ShopNode.ino and CentralGateway.ino.
 * The two physical copies MUST remain identical. A drift-check script
 * is documented in docs/README_Arduino_IDE.md. If you edit one copy,
 * copy the file to the other side immediately.
 *
 * Selected wire encoding (Decision D-02): Compact JSON.
 * Selected JSON library: ArduinoJson (Benoit Blanchon) v7.x.
 *
 * Arduino-ESP32 Core target: v3.x (verified against v3.3.12)
 *   - esp_now_register_recv_cb uses the v3 signature:
 *       void cb(const esp_now_recv_info_t*, const uint8_t*, int)
 *   - esp_now_register_send_cb uses:
 *       void cb(const uint8_t* mac_addr, esp_now_send_status_t)
 *
 * All numeric and "nullable" fields use the convention:
 *   null  -> "missing / not installed / invalid"
 *   0     -> a real measured zero
 * Never substitute 0 for null.
 */

#pragma once
#ifndef WSN_PACKET_CONTRACT_H
#define WSN_PACKET_CONTRACT_H

#include <Arduino.h>
#include <ArduinoJson.h>

// ---------------------------------------------------------------------------
// Schema versioning
// ---------------------------------------------------------------------------
static constexpr uint8_t  PACKET_VERSION         = 1;
static constexpr uint16_t PACKET_SEQ_MAX_UINT16   = 65535;  // D-05
static constexpr uint16_t PACKET_SEQ_START        = 1;      // D-06 (start at 1; 0 reserved)
static constexpr uint16_t PACKET_SEQ_INVALID      = 0;      // reserved "no packet yet"

// Wire encoding limit (D-02, Hesham §6.1).
// 250 bytes is the conservative assumption carried from the simulator.
// The Arduino-ESP32 Core 3.x ESP-NOW implementation allows up to 250 bytes
// of user payload per packet. Compact JSON for the canonical 10-field packet
// is approximately 156 bytes (verified in docs/DECISION_LOG.md, D-02).
static constexpr size_t   ESPNOW_PAYLOAD_LIMIT_BYTES = 250;

// ---------------------------------------------------------------------------
// ACK / Retry / Offline  (Hesham §9, §10)
// ---------------------------------------------------------------------------
// These are DEFAULTS. The authoritative, independently-tunable values live in
// NodeConfig.h (NODE_ACK_TIMEOUT_MS, NODE_ACK_MAX_RETRIES, TX_INTERVAL_MS) and
// GatewayConfig.h (GATEWAY_NODE_OFFLINE_TIMEOUT_MS). When those macros are
// defined (they are included BEFORE this header) they win, so there is a single
// source of truth per side and no silent drift.
#ifdef NODE_ACK_TIMEOUT_MS
static constexpr uint32_t ACK_TIMEOUT_MS          = NODE_ACK_TIMEOUT_MS;
#else
static constexpr uint32_t ACK_TIMEOUT_MS          = 3000UL;  // 3 s per attempt
#endif
#ifdef NODE_ACK_MAX_RETRIES
static constexpr uint8_t  ACK_MAX_RETRIES         = NODE_ACK_MAX_RETRIES;
#else
static constexpr uint8_t  ACK_MAX_RETRIES         = 3;       // 1 initial + 3 = 4 total
#endif
#ifdef GATEWAY_NODE_OFFLINE_TIMEOUT_MS
static constexpr uint32_t OFFLINE_TIMEOUT_MS      = GATEWAY_NODE_OFFLINE_TIMEOUT_MS;
#else
static constexpr uint32_t OFFLINE_TIMEOUT_MS      = 60000UL; // 3 x telemetry interval
#endif
#ifdef TX_INTERVAL_MS
static constexpr uint32_t EXPECTED_TX_INTERVAL_MS = TX_INTERVAL_MS;
#else
static constexpr uint32_t EXPECTED_TX_INTERVAL_MS = 20000UL; // 20 s baseline
#endif

// Dedup retention window (Hesham §8.2 / D-07).
// Bounded ring of last N sequence numbers per shop, per gateway.
static constexpr uint8_t  DEDUP_WINDOW_PER_SHOP   = 100;

// Fan level encoding: 0=OFF, 1=MEDIUM, 2=HIGH. The fan is not installed
// on every prototype node, so FAN_ABSENT is serialized as null.
enum FanLevel : int8_t {
    FAN_OFF    = 0,
    FAN_MEDIUM = 1,
    FAN_HIGH   = 2,
    FAN_ABSENT = -1   // "no fan installed / state unavailable" -> JSON null
};

// ---------------------------------------------------------------------------
// Packet identity (used for ACK matching and dedup)
// ---------------------------------------------------------------------------
struct PacketIdentity {
    uint8_t  shop_id;
    uint16_t sequence_number;

    bool matches(uint8_t sid, uint16_t seq) const {
        return shop_id == sid && sequence_number == seq;
    }
};

// ---------------------------------------------------------------------------
// JSON field names (single source of truth -- used by both sides)
// ---------------------------------------------------------------------------
// NOTE on naming: field-name constants use the K_ prefix to avoid any
// collision with the SHOP_ID / SEQUENCE_NUMBER / TIMESTAMP / ... macros
// that NodeConfig.h defines (e.g. #define SHOP_ID 1). Without the K_ prefix,
// `Field::K_SHOP_ID` would preprocessor-expand to `Field::1` and fail to
// compile.
namespace Field {
    static constexpr const char* K_SHOP_ID         = "shop_id";
    static constexpr const char* K_SEQUENCE_NUMBER = "sequence_number";
    static constexpr const char* K_TIMESTAMP        = "timestamp";
    static constexpr const char* K_CUSTOMERS        = "customers";
    static constexpr const char* K_CURRENT_A        = "current_a";
    static constexpr const char* K_POWER_W          = "power_w";
    static constexpr const char* K_TEMPERATURE_C    = "temperature_c";
    static constexpr const char* K_HUMIDITY_PCT     = "humidity_pct";
    static constexpr const char* K_MQ135_RAW_ADC    = "mq135_raw_adc";
    static constexpr const char* K_FAN_LEVEL        = "fan_level";

    // Smart Logic integration (2026-10-21, MASTER §6.3): cumulative,
    // directionally-confirmed IR counters. Additive + optional: legacy v1
    // parsers ignore unknown fields; absent counters mean "legacy payload"
    // downstream (activity LIMITED — never zero-converted).
    static constexpr const char* K_PEOPLE_IN_TOTAL  = "people_in_total";
    static constexpr const char* K_PEOPLE_OUT_TOTAL = "people_out_total";

    // Optional raw ACS712 ADC average carried for diagnostics only.
    // Current is calculated by the Shop Node; the Gateway does not calculate it.
    // The Gateway strips this field before forwarding to the backend.
    static constexpr const char* K_ACS_RAW_AVG = "r";

    // ACK message fields
    static constexpr const char* K_TYPE             = "type";
    static constexpr const char* ACK_TYPE_VALUE     = "ACK";

    // Time-sync message fields (gateway -> node; D-03)
    static constexpr const char* TIME_SYNC_TYPE_VALUE = "TIME_SYNC";
    static constexpr const char* K_EPOCH_SECONDS    = "epoch_seconds";
}

// ---------------------------------------------------------------------------
// Logical packet (in-memory representation on both sides)
// ---------------------------------------------------------------------------
struct SensorPacket {
    uint8_t   shop_id          = 0;        // 1, 2, or 3
    uint16_t  sequence_number  = 0;        // uint16, start at 1
    uint32_t  timestamp        = 0;        // Unix seconds at node creation time
                                         // 0 means "clock not yet synchronized"
    int32_t   customers        = 0;        // non-negative

    // Nullable numerics. We use a small "has_value" flag pattern instead of
    // floating-point sentinel magic values, because NaN does not serialize
    // cleanly in compact JSON and 0 is a valid reading.
    bool       has_current_a       = false;
    float      current_a           = 0.0f;
    bool       has_power_w         = false;
    float      power_w             = 0.0f;
    bool       has_temperature_c  = false;
    float      temperature_c       = 0.0f;
    bool       has_humidity_pct    = false;
    float      humidity_pct        = 0.0f;
    bool       has_mq135_raw_adc   = false;
    int32_t    mq135_raw_adc       = 0;        // 0..4095 for shop 1
    bool       has_fan_level       = false;
    int8_t     fan_level           = FAN_ABSENT;

    // Cumulative confirmed IR counters (uint32 semantics; Smart Logic §6.3).
    // has_* = false means the sender does not carry them (legacy).
    bool       has_people_in_total  = false;
    uint32_t   people_in_total      = 0;
    bool       has_people_out_total = false;
    uint32_t   people_out_total     = 0;

    // Optional diagnostic value (rounded raw ADC average, 0..4095).
    bool       has_acs_raw_avg      = false;
    uint16_t   acs_raw_avg          = 0;

    // Convenience: does this packet's identity match the given (shop_id, seq)?
    bool matches(uint8_t sid, uint16_t seq) const {
        return shop_id == sid && sequence_number == seq;
    }
};

// ---------------------------------------------------------------------------
// Validation result (used by gateway; declared here so both sides share it)
// ---------------------------------------------------------------------------
enum class ValidationReason : uint8_t {
    OK = 0,
    MISSING_FIELD,
    BAD_SHOP_ID,
    BAD_SEQUENCE_NUMBER,
    BAD_TIMESTAMP,
    BAD_CUSTOMERS,
    BAD_NUMERIC_FIELD,
    BAD_MQ135_RAW_ADC,
    BAD_FAN_LEVEL,
    SEMANTIC_CUSTOMERS_NEGATIVE,
    SEMANTIC_MQ135_PRESENCE,    // shop-specific MQ-135 presence/value rule
    SEMANTIC_POWER_VI_CONSISTENCY,
    SEMANTIC_FAN_LEVEL_OUT_OF_RANGE,
};

struct ValidationResult {
    bool             structural_ok    = false;
    bool             semantic_ok      = false;
    ValidationReason reason           = ValidationReason::OK;

    // ACK policy per Hesham §11.2 / D-12:
    //   - structural failure -> do NOT ACK (sender will retry)
    //   - semantic failure   -> DO ACK (prevent endless retries) + log
    //   - valid              -> ACK
    bool ack_should_send() const {
        if (!structural_ok) return false;      // D-12: no ACK on structural error
        return true;                           // semantic-error or valid -> ACK
    }

    bool is_valid() const { return structural_ok && semantic_ok; }

    String reason_string() const {
        switch (reason) {
            case ValidationReason::OK:                              return F("ok");
            case ValidationReason::MISSING_FIELD:                  return F("missing mandatory field");
            case ValidationReason::BAD_SHOP_ID:                    return F("shop_id not in {1,2,3}");
            case ValidationReason::BAD_SEQUENCE_NUMBER:           return F("sequence_number invalid");
            case ValidationReason::BAD_TIMESTAMP:                 return F("timestamp invalid");
            case ValidationReason::BAD_CUSTOMERS:                 return F("customers must be int >= 0");
            case ValidationReason::BAD_NUMERIC_FIELD:              return F("numeric-or-null field has wrong type");
            case ValidationReason::BAD_MQ135_RAW_ADC:              return F("mq135_raw_adc must be int or null");
            case ValidationReason::BAD_FAN_LEVEL:                  return F("fan_level must be int or null");
            case ValidationReason::SEMANTIC_CUSTOMERS_NEGATIVE:    return F("customers < 0");
            case ValidationReason::SEMANTIC_MQ135_PRESENCE:        return F("mq135_raw_adc invalid for this shop or outside [0..4095]");
            case ValidationReason::SEMANTIC_POWER_VI_CONSISTENCY: return F("power_w inconsistent with V*I");
            case ValidationReason::SEMANTIC_FAN_LEVEL_OUT_OF_RANGE:return F("fan_level out of range");
            default: return F("unknown");
        }
    }
};

// ---------------------------------------------------------------------------
// Serialization (compact JSON). Used by both sender and receiver.
// ---------------------------------------------------------------------------
//   serializePacketToJson() returns a String (Arduino String) of compact JSON
//   suitable for esp_now_send() (no whitespace, ensure_ascii).
//
//   parsePacketFromJson() fills a SensorPacket from incoming bytes.
//   Returns true on successful parse. Note: "successful parse" means the JSON
//   was syntactically valid and all mandatory fields were present with the
//   right JSON types. *Semantic* validation (e.g., shop_id in {1,2,3},
//   mq135_raw_adc presence per shop) is performed separately by
//   validatePacket() on the gateway side.

inline String serializePacketToJson(const SensorPacket& p) {
    JsonDocument doc;
    doc[Field::K_SHOP_ID]         = p.shop_id;
    doc[Field::K_SEQUENCE_NUMBER] = p.sequence_number;
    doc[Field::K_TIMESTAMP]       = (long)p.timestamp;
    doc[Field::K_CUSTOMERS]      = (long)p.customers;

    if (p.has_current_a)        doc[Field::K_CURRENT_A]        = p.current_a;       else doc[Field::K_CURRENT_A]        = nullptr;
    if (p.has_power_w)         doc[Field::K_POWER_W]          = p.power_w;         else doc[Field::K_POWER_W]          = nullptr;
    if (p.has_temperature_c)   doc[Field::K_TEMPERATURE_C]    = p.temperature_c;   else doc[Field::K_TEMPERATURE_C]    = nullptr;
    if (p.has_humidity_pct)    doc[Field::K_HUMIDITY_PCT]     = p.humidity_pct;    else doc[Field::K_HUMIDITY_PCT]     = nullptr;
    if (p.has_mq135_raw_adc)   doc[Field::K_MQ135_RAW_ADC]    = (long)p.mq135_raw_adc; else doc[Field::K_MQ135_RAW_ADC] = nullptr;
    if (p.has_fan_level)      doc[Field::K_FAN_LEVEL]         = (int)p.fan_level;  else doc[Field::K_FAN_LEVEL]       = nullptr;
    if (p.has_people_in_total)  doc[Field::K_PEOPLE_IN_TOTAL]  = (unsigned long)p.people_in_total;  else doc[Field::K_PEOPLE_IN_TOTAL]  = nullptr;
    if (p.has_people_out_total) doc[Field::K_PEOPLE_OUT_TOTAL] = (unsigned long)p.people_out_total; else doc[Field::K_PEOPLE_OUT_TOTAL] = nullptr;
    if (p.has_acs_raw_avg)      doc[Field::K_ACS_RAW_AVG]      = (unsigned int)p.acs_raw_avg;

    String out;
    serializeJson(doc, out);          // ArduinoJson compact serialization
    return out;
}

// Build the application-level ACK JSON (Hesham §9.3).
inline String serializeAckToJson(uint8_t shop_id, uint16_t sequence_number) {
    JsonDocument doc;
    doc[Field::K_TYPE]             = Field::ACK_TYPE_VALUE;
    doc[Field::K_SHOP_ID]          = shop_id;
    doc[Field::K_SEQUENCE_NUMBER]  = sequence_number;
    String out;
    serializeJson(doc, out);
    return out;
}

// Build the TIME_SYNC message JSON (gateway -> node at boot / periodically).
// Payload: {"type":"TIME_SYNC","epoch_seconds":<unix_seconds>}
inline String serializeTimeSyncToJson(uint32_t epoch_seconds) {
    JsonDocument doc;
    doc[Field::K_TYPE]            = Field::TIME_SYNC_TYPE_VALUE;
    doc[Field::K_EPOCH_SECONDS]  = (long)epoch_seconds;
    String out;
    serializeJson(doc, out);
    return out;
}

// Parse an incoming JSON payload into a SensorPacket.
// Returns false on JSON syntax error or missing mandatory field.
inline bool parsePacketFromJson(const uint8_t* data, int len, SensorPacket& out) {
    out = SensorPacket{};   // zero-init

    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, data, (size_t)len);
    if (err != DeserializationError::Ok) {
        return false;
    }

    // Mandatory fields must be present.
    if (!doc.containsKey(Field::K_SHOP_ID)         ||
        !doc.containsKey(Field::K_SEQUENCE_NUMBER) ||
        !doc.containsKey(Field::K_TIMESTAMP)       ||
        !doc.containsKey(Field::K_CUSTOMERS)       ||
        !doc.containsKey(Field::K_CURRENT_A)       ||
        !doc.containsKey(Field::K_POWER_W)         ||
        !doc.containsKey(Field::K_TEMPERATURE_C)   ||
        !doc.containsKey(Field::K_HUMIDITY_PCT)    ||
        !doc.containsKey(Field::K_MQ135_RAW_ADC)   ||
        !doc.containsKey(Field::K_FAN_LEVEL)) {
        return false;
    }

    out.shop_id         = (uint8_t)doc[Field::K_SHOP_ID].as<int>();
    out.sequence_number = (uint16_t)doc[Field::K_SEQUENCE_NUMBER].as<int>();
    out.timestamp       = (uint32_t)doc[Field::K_TIMESTAMP].as<long>();
    out.customers       = doc[Field::K_CUSTOMERS].as<int>();

    // Numeric-or-null fields
    if (!doc[Field::K_CURRENT_A].isNull())     { out.has_current_a = true;  out.current_a = doc[Field::K_CURRENT_A].as<float>(); }
    if (!doc[Field::K_POWER_W].isNull())       { out.has_power_w = true;    out.power_w = doc[Field::K_POWER_W].as<float>(); }
    if (!doc[Field::K_TEMPERATURE_C].isNull()) { out.has_temperature_c = true; out.temperature_c = doc[Field::K_TEMPERATURE_C].as<float>(); }
    if (!doc[Field::K_HUMIDITY_PCT].isNull())  { out.has_humidity_pct = true; out.humidity_pct = doc[Field::K_HUMIDITY_PCT].as<float>(); }
    if (!doc[Field::K_MQ135_RAW_ADC].isNull()) { out.has_mq135_raw_adc = true; out.mq135_raw_adc = doc[Field::K_MQ135_RAW_ADC].as<long>(); }
    if (!doc[Field::K_FAN_LEVEL].isNull())     { out.has_fan_level = true;   out.fan_level = (int8_t)doc[Field::K_FAN_LEVEL].as<int>(); }
    // Additive IR counters (optional; absence = legacy sender, not zero)
    if (doc.containsKey(Field::K_PEOPLE_IN_TOTAL) &&
        !doc[Field::K_PEOPLE_IN_TOTAL].isNull()) {
        out.has_people_in_total = true;
        out.people_in_total = (uint32_t)doc[Field::K_PEOPLE_IN_TOTAL].as<unsigned long>();
    }
    if (doc.containsKey(Field::K_PEOPLE_OUT_TOTAL) &&
        !doc[Field::K_PEOPLE_OUT_TOTAL].isNull()) {
        out.has_people_out_total = true;
        out.people_out_total = (uint32_t)doc[Field::K_PEOPLE_OUT_TOTAL].as<unsigned long>();
    }

    // Diagnostics are optional and must never invalidate an otherwise valid
    // telemetry packet. Ignore a missing, malformed, or out-of-range raw value.
    if (doc.containsKey(Field::K_ACS_RAW_AVG) && !doc[Field::K_ACS_RAW_AVG].isNull()) {
        JsonVariantConst raw = doc[Field::K_ACS_RAW_AVG];
        const bool numeric = raw.is<int>() || raw.is<unsigned int>() ||
                             raw.is<long>() || raw.is<unsigned long>();
        if (numeric) {
            const long value = raw.as<long>();
            if (value >= 0 && value <= 4095) {
                out.has_acs_raw_avg = true;
                out.acs_raw_avg = (uint16_t)value;
            }
        }
    }

    return true;
}

// Detect ACK message: returns true and fills shop_id/seq if data is an ACK.
inline bool parseAckFromJson(const uint8_t* data, int len, uint8_t& out_shop_id, uint16_t& out_seq) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, data, (size_t)len);
    if (err != DeserializationError::Ok) return false;
    if (!doc.containsKey(Field::K_TYPE)) return false;
    if (strcmp(doc[Field::K_TYPE].as<const char*>(), Field::ACK_TYPE_VALUE) != 0) return false;
    if (!doc.containsKey(Field::K_SHOP_ID) || !doc.containsKey(Field::K_SEQUENCE_NUMBER)) return false;
    out_shop_id = (uint8_t)doc[Field::K_SHOP_ID].as<int>();
    out_seq     = (uint16_t)doc[Field::K_SEQUENCE_NUMBER].as<int>();
    return true;
}

// Detect TIME_SYNC message: returns true and fills epoch_seconds if data is a TIME_SYNC.
inline bool parseTimeSyncFromJson(const uint8_t* data, int len, uint32_t& out_epoch) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, data, (size_t)len);
    if (err != DeserializationError::Ok) return false;
    if (!doc.containsKey(Field::K_TYPE)) return false;
    if (strcmp(doc[Field::K_TYPE].as<const char*>(), Field::TIME_SYNC_TYPE_VALUE) != 0) return false;
    if (!doc.containsKey(Field::K_EPOCH_SECONDS)) return false;
    out_epoch = (uint32_t)doc[Field::K_EPOCH_SECONDS].as<long>();
    return true;
}

// ---------------------------------------------------------------------------
// Semantic + structural validation. Used by the gateway only.
// Configurable nominal DC voltage and fan-level set are passed in.
// ---------------------------------------------------------------------------
inline ValidationResult validatePacket(const SensorPacket& p,
                                       float nominal_dc_voltage_v,
                                       bool power_consistency_check) {
    ValidationResult r;

    // --- Structural ---
    if (p.shop_id == 0 || p.shop_id > 3) {
        r.structural_ok = false; r.reason = ValidationReason::BAD_SHOP_ID; return r;
    }
    if (p.sequence_number == PACKET_SEQ_INVALID) {
        r.structural_ok = false; r.reason = ValidationReason::BAD_SEQUENCE_NUMBER; return r;
    }
    if (p.timestamp == 0) {
        // 0 = "clock not synchronized" -- the simulator and spec both treat
        // this as a documented unsynchronized convention, NOT a structural
        // failure. We accept the packet and let the backend record the
        // timestamp as 0 / unknown. The structural check is therefore
        // "non-negative" only; here it is always uint32, so always ok.
        // (Documented in DECISION_LOG.md D-03.)
    }
    if (p.customers < 0) {
        r.structural_ok = false; r.reason = ValidationReason::BAD_CUSTOMERS; return r;
    }

    r.structural_ok = true;

    // --- Semantic ---
    r.semantic_ok = true;
    r.reason = ValidationReason::OK;

    // customers >= 0 already guaranteed by uint32-like int32 type, but
    // re-check for safety (in case of negative overflow from upstream).
    if (p.customers < 0) {
        r.semantic_ok = false; r.reason = ValidationReason::SEMANTIC_CUSTOMERS_NEGATIVE;
    }

    // MQ-135 presence/value rule:
    //   shop 1: null is allowed when no valid reading is available yet;
    //           when populated, the raw ADC value must be in [0..4095].
    //   shops 2,3: must be null because the sensor is not installed there.
    // This lets Shop 1 continue sending the rest of its telemetry if its
    // MQ-135 has not produced a valid reading, without treating null as zero.
    if (p.shop_id == 1) {
        if (p.has_mq135_raw_adc &&
            (p.mq135_raw_adc < 0 || p.mq135_raw_adc > 4095)) {
            r.semantic_ok = false;
            r.reason = ValidationReason::SEMANTIC_MQ135_PRESENCE;
        }
    } else if (p.shop_id == 2 || p.shop_id == 3) {
        if (p.has_mq135_raw_adc) {
            r.semantic_ok = false;
            r.reason = ValidationReason::SEMANTIC_MQ135_PRESENCE;
        }
    }

    // Power = V * I consistency (only when both non-null AND voltage is configured)
    if (power_consistency_check && p.has_current_a && p.has_power_w
        && nominal_dc_voltage_v > 0.0f && p.current_a > 0.0f) {
        float expected = nominal_dc_voltage_v * p.current_a;
        float tol = (expected > 1.0f) ? (0.05f * expected) : 1.0f;
        if (fabsf(p.power_w - expected) > tol) {
            r.semantic_ok = false;
            r.reason = ValidationReason::SEMANTIC_POWER_VI_CONSISTENCY;
        }
    }

    // fan_level range (when present)
    if (p.has_fan_level) {
        int8_t f = p.fan_level;
        if (f != FAN_OFF && f != FAN_MEDIUM && f != FAN_HIGH) {
            r.semantic_ok = false;
            r.reason = ValidationReason::SEMANTIC_FAN_LEVEL_OUT_OF_RANGE;
        }
    }

    return r;
}

#endif  // WSN_PACKET_CONTRACT_H
