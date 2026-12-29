/*
 * ControlContract.h  --  Control-plane packet definitions for the Smart Shops
 * WSN project. SEPARATE from PacketContract.h to keep the existing
 * telemetry contract (sensor readings, ACKs, TIME_SYNC) unchanged.
 *
 * Implementer: Mohamed Alaa.
 * Authoritative spec source: Mohamed Hesham, WSN v2.0 (Corrected), 10 Oct 2026.
 * Fan-control extension requested by master prompt §4.
 *
 * Communication flow:
 *   Dashboard -> Flask -> POST /api/control/commands/next (gateway polls)
 *   Gateway  -> ESP-NOW CMD packet -> Target shop node
 *   Node     -> applies PWM, builds CMD_RESULT packet -> ESP-NOW -> gateway
 *   Gateway  -> POST /api/control/commands/<command_id>/result -> Flask -> Dashboard
 *
 * Wire encoding: compact JSON via ArduinoJson (consistent with telemetry
 * packet). Variable-length string fields are bounded by the JsonDocument
 * capacity (which ArduinoJson enforces at allocation time) and validated
 * on parse.
 *
 * Command lifecycle (master prompt §6):
 *   PENDING    -- stored in Flask, awaiting gateway retrieval
 *   DISPATCHED -- gateway has transmitted the CMD packet over ESP-NOW
 *   ACCEPTED   -- node has acknowledged receipt (radio-level only)
 *   EXECUTED   -- node has applied the PWM and sent CMD_RESULT
 *   FAILED      -- node reported an error applying the command
 *   TIMEOUT    -- gateway gave up after bounded retries with no result
 *
 * NOTE: a successful radio send callback is NOT proof the node received
 * or executed the command (master prompt §6). Only a CMD_RESULT with
 * status=EXECUTED from the target node counts as proof of execution.
 */

#pragma once
#ifndef WSN_CONTROL_CONTRACT_H
#define WSN_CONTROL_CONTRACT_H

#include <Arduino.h>
#include <ArduinoJson.h>

// ===========================================================================
// Command lifecycle states (master prompt §6)
// ===========================================================================
namespace CommandStatus {
    static constexpr const char* PENDING    = "PENDING";
    static constexpr const char* DISPATCHED = "DISPATCHED";
    static constexpr const char* ACCEPTED   = "ACCEPTED";
    static constexpr const char* EXECUTED   = "EXECUTED";
    static constexpr const char* FAILED      = "FAILED";
    static constexpr const char* TIMEOUT    = "TIMEOUT";
}

// ===========================================================================
// Command types (extensible -- currently only SET_FAN_LEVEL)
// ===========================================================================
namespace CommandType {
    static constexpr const char* SET_FAN_LEVEL = "SET_FAN_LEVEL";
}

// ===========================================================================
// Error codes returned in CMD_RESULT packets when status=FAILED
// ===========================================================================
namespace CommandError {
    static constexpr const char* NONE              = "";
    static constexpr const char* INVALID_LEVEL     = "INVALID_LEVEL";        // fan_level outside 0..2
    static constexpr const char* HARDWARE_NOT_READY = "HARDWARE_NOT_READY";  // LEDC not attached, MOSFET not connected
    static constexpr const char* UNKNOWN_COMMAND   = "UNKNOWN_COMMAND";    // command_type not recognized
    static constexpr const char* WRONG_SHOP         = "WRONG_SHOP";          // CMD sent to the wrong shop_id
}

// ===========================================================================
// Wire message JSON field names (K_ prefix to avoid macro collisions,
// same convention as PacketContract.h)
// ===========================================================================
namespace CField {
    // CMD packet (gateway -> node):
    static constexpr const char* K_TYPE             = "type";
    static constexpr const char* CMD_TYPE_VALUE    = "CMD";
    static constexpr const char* K_COMMAND_ID       = "command_id";      // string, max 31 chars + null
    static constexpr const char* K_SHOP_ID          = "shop_id";
    static constexpr const char* K_COMMAND_TYPE     = "command_type";    // "SET_FAN_LEVEL"
    static constexpr const char* K_FAN_LEVEL         = "fan_level";       // 0..2
    static constexpr const char* K_PROTOCOL_VERSION = "protocol_version";
    static constexpr const char* K_ISSUED_AT        = "issued_at";       // Unix seconds when Flask created the command

    // CMD_RESULT packet (node -> gateway):
    static constexpr const char* CMD_RESULT_TYPE_VALUE = "CMD_RESULT";
    static constexpr const char* K_STATUS              = "status";       // EXECUTED, FAILED, etc.
    static constexpr const char* K_APPLIED_FAN_LEVEL   = "applied_fan_level"; // 0..2 or null
    static constexpr const char* K_ERROR                = "error";       // empty string if no error
    static constexpr const char* K_EXECUTED_AT          = "executed_at"; // Unix seconds at the node

    // CMD_ACK packet (node -> gateway, sent before CMD_RESULT; optional fast-ack):
    // Useful for the gateway to know the command was received even before
    // the fan PWM has been applied. Distinct from the telemetry ACK to
    // prevent confusion.
    static constexpr const char* CMD_ACK_TYPE_VALUE = "CMD_ACK";
}

// ===========================================================================
// Static limits (so fixed-size buffers in node and gateway can be sized)
// ===========================================================================
static constexpr uint8_t  COMMAND_ID_MAX_LEN     = 31;   // max chars (excl. null)
static constexpr uint8_t  COMMAND_ID_BUF_SIZE     = 32;   // 31 chars + null
static constexpr uint8_t  CONTROL_PACKET_MAX_BYTES = 200;  // well under ESP-NOW 250-byte limit
static constexpr uint8_t  COMMAND_PROTOCOL_VERSION = 1;

// ===========================================================================
// In-memory representation of a control command
// ===========================================================================
struct ControlCommand {
    char      command_id[COMMAND_ID_BUF_SIZE] = {0};
    uint8_t   shop_id                          = 0;     // 1, 2, or 3
    char      command_type[24]                  = {0};   // "SET_FAN_LEVEL"
    int8_t    fan_level                          = -1;    // 0..2, or -1 if absent
    uint8_t   protocol_version                  = COMMAND_PROTOCOL_VERSION;
    uint32_t  issued_at                          = 0;     // Unix seconds
};

// In-memory representation of a control result
struct ControlResult {
    char      command_id[COMMAND_ID_BUF_SIZE] = {0};
    uint8_t   shop_id                          = 0;
    char      status[16]                         = {0};   // "EXECUTED" etc.
    int8_t    applied_fan_level                 = -1;    // 0..2, or -1 if null
    char      error[24]                          = {0};
    uint32_t  executed_at                        = 0;
};

// ===========================================================================
// Serialize a CMD packet to compact JSON (gateway -> node).
// ===========================================================================
inline String serializeControlCommandToJson(const ControlCommand& c) {
    JsonDocument doc;
    doc[CField::K_TYPE]             = CField::CMD_TYPE_VALUE;
    doc[CField::K_COMMAND_ID]       = c.command_id;
    doc[CField::K_SHOP_ID]          = c.shop_id;
    doc[CField::K_COMMAND_TYPE]     = c.command_type;
    doc[CField::K_FAN_LEVEL]        = (int)c.fan_level;
    doc[CField::K_PROTOCOL_VERSION] = (int)c.protocol_version;
    doc[CField::K_ISSUED_AT]        = (long)c.issued_at;
    String out;
    serializeJson(doc, out);
    return out;
}

// Serialize a CMD_RESULT packet to compact json (node -> gateway).
inline String serializeControlResultToJson(const ControlResult& r) {
    JsonDocument doc;
    doc[CField::K_TYPE]                = CField::CMD_RESULT_TYPE_VALUE;
    doc[CField::K_COMMAND_ID]           = r.command_id;
    doc[CField::K_SHOP_ID]              = r.shop_id;
    doc[CField::K_STATUS]               = r.status;
    if (r.applied_fan_level >= 0) {
        doc[CField::K_APPLIED_FAN_LEVEL] = (int)r.applied_fan_level;
    } else {
        doc[CField::K_APPLIED_FAN_LEVEL] = nullptr;
    }
    doc[CField::K_ERROR]       = r.error;
    doc[CField::K_EXECUTED_AT] = (long)r.executed_at;
    String out;
    serializeJson(doc, out);
    return out;
}

// Serialize a CMD_ACK packet (node -> gateway, fast-ack of receipt).
inline String serializeControlAckToJson(const char* command_id, uint8_t shop_id) {
    JsonDocument doc;
    doc[CField::K_TYPE]        = CField::CMD_ACK_TYPE_VALUE;
    doc[CField::K_COMMAND_ID]  = command_id;
    doc[CField::K_SHOP_ID]      = shop_id;
    String out;
    serializeJson(doc, out);
    return out;
}

// ===========================================================================
// Parse an incoming CMD packet (node side). Returns true on success.
// ===========================================================================
inline bool parseControlCommandFromJson(const uint8_t* data, int len, ControlCommand& out) {
    out = ControlCommand{};
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, data, (size_t)len);
    if (err != DeserializationError::Ok) return false;
    if (!doc.containsKey(CField::K_TYPE)) return false;
    if (strcmp(doc[CField::K_TYPE].as<const char*>(), CField::CMD_TYPE_VALUE) != 0) return false;
    if (!doc.containsKey(CField::K_COMMAND_ID) ||
        !doc.containsKey(CField::K_SHOP_ID) ||
        !doc.containsKey(CField::K_COMMAND_TYPE) ||
        !doc.containsKey(CField::K_FAN_LEVEL) ||
        !doc.containsKey(CField::K_PROTOCOL_VERSION)) return false;

    const char* cid = doc[CField::K_COMMAND_ID].as<const char*>();
    if (!cid) return false;
    if (strlen(cid) > COMMAND_ID_MAX_LEN) return false;
    strncpy(out.command_id, cid, COMMAND_ID_MAX_LEN);
    out.command_id[COMMAND_ID_MAX_LEN] = '\0';

    out.shop_id          = (uint8_t)doc[CField::K_SHOP_ID].as<int>();
    const char* ct       = doc[CField::K_COMMAND_TYPE].as<const char*>();
    if (ct) {
        strncpy(out.command_type, ct, sizeof(out.command_type) - 1);
        out.command_type[sizeof(out.command_type) - 1] = '\0';
    }
    out.fan_level        = (int8_t)doc[CField::K_FAN_LEVEL].as<int>();
    out.protocol_version = (uint8_t)doc[CField::K_PROTOCOL_VERSION].as<int>();
    if (doc.containsKey(CField::K_ISSUED_AT)) {
        out.issued_at = (uint32_t)doc[CField::K_ISSUED_AT].as<long>();
    }
    return true;
}

// Parse an incoming CMD_RESULT packet (gateway side).
inline bool parseControlResultFromJson(const uint8_t* data, int len, ControlResult& out) {
    out = ControlResult{};
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, data, (size_t)len);
    if (err != DeserializationError::Ok) return false;
    if (!doc.containsKey(CField::K_TYPE)) return false;
    if (strcmp(doc[CField::K_TYPE].as<const char*>(), CField::CMD_RESULT_TYPE_VALUE) != 0) return false;
    if (!doc.containsKey(CField::K_COMMAND_ID) ||
        !doc.containsKey(CField::K_SHOP_ID) ||
        !doc.containsKey(CField::K_STATUS)) return false;

    const char* cid = doc[CField::K_COMMAND_ID].as<const char*>();
    if (!cid) return false;
    if (strlen(cid) > COMMAND_ID_MAX_LEN) return false;
    strncpy(out.command_id, cid, COMMAND_ID_MAX_LEN);
    out.command_id[COMMAND_ID_MAX_LEN] = '\0';

    out.shop_id = (uint8_t)doc[CField::K_SHOP_ID].as<int>();
    const char* st = doc[CField::K_STATUS].as<const char*>();
    if (st) {
        strncpy(out.status, st, sizeof(out.status) - 1);
        out.status[sizeof(out.status) - 1] = '\0';
    }
    if (!doc[CField::K_APPLIED_FAN_LEVEL].isNull()) {
        out.applied_fan_level = (int8_t)doc[CField::K_APPLIED_FAN_LEVEL].as<int>();
    }
    if (doc.containsKey(CField::K_ERROR)) {
        const char* e = doc[CField::K_ERROR].as<const char*>();
        if (e) {
            strncpy(out.error, e, sizeof(out.error) - 1);
            out.error[sizeof(out.error) - 1] = '\0';
        }
    }
    if (doc.containsKey(CField::K_EXECUTED_AT)) {
        out.executed_at = (uint32_t)doc[CField::K_EXECUTED_AT].as<long>();
    }
    return true;
}

// Parse a CMD_ACK packet (gateway side, fast-ack).
inline bool parseControlAckFromJson(const uint8_t* data, int len,
                                    char* out_command_id, size_t out_buf_size,
                                    uint8_t& out_shop_id) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, data, (size_t)len);
    if (err != DeserializationError::Ok) return false;
    if (!doc.containsKey(CField::K_TYPE)) return false;
    if (strcmp(doc[CField::K_TYPE].as<const char*>(), CField::CMD_ACK_TYPE_VALUE) != 0) return false;
    if (!doc.containsKey(CField::K_COMMAND_ID) || !doc.containsKey(CField::K_SHOP_ID)) return false;
    const char* cid = doc[CField::K_COMMAND_ID].as<const char*>();
    if (!cid) return false;
    if (strlen(cid) >= out_buf_size) return false;
    strcpy(out_command_id, cid);
    out_shop_id = (uint8_t)doc[CField::K_SHOP_ID].as<int>();
    return true;
}

// ===========================================================================
// Validate a parsed ControlCommand (semantic checks).
// ===========================================================================
enum class ControlValidationReason : uint8_t {
    OK = 0,
    BAD_SHOP_ID,
    BAD_PROTOCOL_VERSION,
    UNKNOWN_COMMAND_TYPE,
    BAD_FAN_LEVEL,
};
struct ControlValidationResult {
    bool             ok = false;
    ControlValidationReason reason = ControlValidationReason::OK;
    String reason_string() const {
        switch (reason) {
            case ControlValidationReason::OK:                     return F("ok");
            case ControlValidationReason::BAD_SHOP_ID:           return F("shop_id not in {1,2,3}");
            case ControlValidationReason::BAD_PROTOCOL_VERSION:  return F("protocol_version mismatch");
            case ControlValidationReason::UNKNOWN_COMMAND_TYPE:  return F("unknown command_type");
            case ControlValidationReason::BAD_FAN_LEVEL:          return F("fan_level out of range 0..2");
            default: return F("unknown");
        }
    }
};
inline ControlValidationResult validateControlCommand(const ControlCommand& c) {
    ControlValidationResult r;
    if (c.shop_id < 1 || c.shop_id > 3) {
        r.reason = ControlValidationReason::BAD_SHOP_ID; return r;
    }
    if (c.protocol_version != COMMAND_PROTOCOL_VERSION) {
        r.reason = ControlValidationReason::BAD_PROTOCOL_VERSION; return r;
    }
    if (strcmp(c.command_type, CommandType::SET_FAN_LEVEL) != 0) {
        r.reason = ControlValidationReason::UNKNOWN_COMMAND_TYPE; return r;
    }
    if (c.fan_level < 0 || c.fan_level > 2) {
        r.reason = ControlValidationReason::BAD_FAN_LEVEL; return r;
    }
    r.ok = true;
    r.reason = ControlValidationReason::OK;
    return r;
}

#endif  // WSN_CONTROL_CONTRACT_H
