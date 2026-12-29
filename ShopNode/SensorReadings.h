/*
 * SensorReadings.h  --  Hardware access for ShopNode.ino.
 *
 * Keeps sensor reading (DHT11/DHT22, IR pair, ACS712, MQ-135) separate from the
 * communication logic (packet build, ESP-NOW send/ACK retry). Implements
 * the two-IR directional counting state machine per Hesham §4.2 CONFIRMED.
 *
 * The IR state machine mirrors the simulator's ir_state_machine.py exactly,
 * so the simulator-validated behavior is preserved on hardware. The state
 * names (IDLE, IR1_ACTIVE, IR2_ACTIVE, BOTH_BLOCKED) and the transition
 * table match the simulator's IRState enum 1:1.
 *
 * IMPORTANT: physical IR sensors are noisy. The debounce values in
 * NodeConfig.h are starting points; tune them on the actual hardware.
 */

#pragma once
#ifndef WSN_SENSOR_READINGS_H
#define WSN_SENSOR_READINGS_H

#include <Arduino.h>
#include <DHT.h>            // Adafruit DHT sensor library (sensor type configured in NodeConfig.h)
#include "NodeConfig.h"

// ===========================================================================
// Two-IR directional customer-counting state machine
// (mirrors simulator/ir_state_machine.py)
// ===========================================================================
enum class IRState : uint8_t {
    IDLE         = 0,
    IR1_ACTIVE   = 1,    // IR1 triggered first, waiting for IR2 (entry)
    IR2_ACTIVE   = 2,    // IR2 triggered first, waiting for IR1 (exit)
    BOTH_BLOCKED = 3,    // direction inferred; waiting for both sensors to clear
};

class IRDirectionalCounter {
public:
    IRDirectionalCounter(uint8_t ir1_pin, uint8_t ir2_pin,
                        uint16_t debounce_ms,
                        uint16_t incomplete_timeout_ms,
                        uint16_t simultaneous_window_ms)
        : _ir1(ir1_pin), _ir2(ir2_pin),
          _debounce(debounce_ms),
          _incomplete(incomplete_timeout_ms),
          _simultaneous(simultaneous_window_ms),
          _count(0),
          _in_total(0), _out_total(0),
          _state(IRState::IDLE),
          _pending_start(0),
          _last_ir1(0), _last_ir2(0),
          _ir1_active(false), _ir2_active(false),
          _anomaly_simultaneous(0),
          _anomaly_incomplete(0),
          _anomaly_negative(0),
          _anomaly_bounce(0)
        {}

    void begin() {
        // Per SENSORS.docx: IR obstacle modules are active-LOW (output LOW
        // when an obstacle is detected). We use internal pull-ups only if
        // the module truly has an open-collector output; many 5 V modules
        // drive HIGH/LOW actively, so we leave the pins INPUT (no pull-up)
        // to avoid back-feeding the module. Confirm on the actual module.
        pinMode(_ir1, INPUT_PULLUP);
        pinMode(_ir2, INPUT_PULLUP);
    }

    // Poll the two IR pins. Call frequently (every IR_POLL_INTERVAL_MS) from
    // loop(). Returns one of "ENTRY", "EXIT", "DISCARD", "PENDING",
    // "CLEAR", "NOOP" -- the simulator's outcome strings, for parity with
    // the simulator's test logs.
    String tick(uint32_t now_ms) {
        // Time-out an incomplete sequence (Hesham §4.2 requirement 4)
        if (_state == IRState::IR1_ACTIVE || _state == IRState::IR2_ACTIVE) {
            if (_pending_start != 0 &&
                (now_ms - _pending_start) > _incomplete) {
                _anomaly_incomplete++;
                _state = IRState::IDLE;
                _pending_start = 0;
                return F("DISCARD");
            }
        }

        bool a1 = _read_active(_ir1, _ir1_active);
        bool a2 = _read_active(_ir2, _ir2_active);

        // Handle CLEAR (both sensors released) while in BOTH_BLOCKED
        if (_state == IRState::BOTH_BLOCKED) {
            if (!_ir1_active && !_ir2_active) {
                _state = IRState::IDLE;
                _pending_start = 0;
                return F("CLEAR");
            }
            return F("NOOP");
        }

        // No new event if both pins are inactive (and we were already IDLE)
        if (!a1 && !a2) return F("NOOP");

        // Simultaneous-detection check (only when already in a pending state)
        if (_state == IRState::IR1_ACTIVE || _state == IRState::IR2_ACTIVE) {
            // If both edges happened "around the same time", discard as ambiguous
            // (Hesham §4.2 requirement 2).
            if (a1 && a2 &&
                abs((long)(now_ms - _pending_start)) <= (long)_simultaneous) {
                _anomaly_simultaneous++;
                _state = IRState::BOTH_BLOCKED;
                _pending_start = 0;
                return F("DISCARD");
            }
        }

        // Apply per-sensor debounce for new activations
        if (a1 && _state != IRState::IR1_ACTIVE) {
            if (_last_ir1 != 0 && (now_ms - _last_ir1) < _debounce) {
                _anomaly_bounce++;
                return F("NOOP");
            }
            _last_ir1 = now_ms;
        }
        if (a2 && _state != IRState::IR2_ACTIVE) {
            if (_last_ir2 != 0 && (now_ms - _last_ir2) < _debounce) {
                _anomaly_bounce++;
                return F("NOOP");
            }
            _last_ir2 = now_ms;
        }

        // IDLE -> pick up first sensor
        if (_state == IRState::IDLE) {
            if (a1) { _state = IRState::IR1_ACTIVE; _pending_start = now_ms; return F("PENDING"); }
            if (a2) { _state = IRState::IR2_ACTIVE; _pending_start = now_ms; return F("PENDING"); }
        }
        // IR1_ACTIVE -> IR2 means ENTRY
        else if (_state == IRState::IR1_ACTIVE) {
            if (a2) { return _complete_entry(); }
        }
        // IR2_ACTIVE -> IR1 means EXIT
        else if (_state == IRState::IR2_ACTIVE) {
            if (a1) { return _complete_exit(); }
        }

        return F("NOOP");
    }

    int32_t count() const { return _count; }

    // Smart Logic integration (2026-10-21, MASTER §6.3): cumulative,
    // directionally-confirmed counters. Entry totals increment on confirmed
    // entries; exit totals increment only when a confirmed exit actually
    // decrements an occupied shop. An underflow exit is discarded and must
    // not be reported as a customer leaving.
    uint32_t inTotal() const  { return _in_total; }
    uint32_t outTotal() const { return _out_total; }

    // Snapshot for diagnostics (matches the simulator's snapshot())
    String snapshot() const {
        String s = F("count="); s += _count;
        s += F("; state=");
        switch (_state) {
            case IRState::IDLE:         s += F("IDLE"); break;
            case IRState::IR1_ACTIVE:   s += F("IR1_ACTIVE"); break;
            case IRState::IR2_ACTIVE:   s += F("IR2_ACTIVE"); break;
            case IRState::BOTH_BLOCKED: s += F("BOTH_BLOCKED"); break;
        }
        s += F("; ir1=");  s += (_ir1_active ? '1' : '0');
        s += F("; ir2=");  s += (_ir2_active ? '1' : '0');
        s += F("; anom_sim="); s += _anomaly_simultaneous;
        s += F("; anom_inc="); s += _anomaly_incomplete;
        s += F("; anom_neg="); s += _anomaly_negative;
        s += F("; anom_bnc="); s += _anomaly_bounce;
        return s;
    }

private:
    uint8_t  _ir1, _ir2;
    uint16_t _debounce, _incomplete, _simultaneous;

    int32_t  _count;
    uint32_t _in_total, _out_total;   // cumulative confirmed events (§6.3)
    IRState  _state;
    uint32_t _pending_start;
    uint32_t _last_ir1, _last_ir2;
    bool     _ir1_active, _ir2_active;

    uint32_t _anomaly_simultaneous, _anomaly_incomplete,
             _anomaly_negative, _anomaly_bounce;

    // Read the IR pin and apply active-LOW interpretation. Update the cached
    // "currently active" flag (used by BOTH_BLOCKED release detection).
    bool _read_active(uint8_t pin, bool& cached) {
        int v = digitalRead(pin);
        // Active-LOW: LOW == obstacle detected == "active"
        bool active = (v == LOW);
        cached = active;
        return active;
    }

    String _complete_entry() {
        _count++;
        _in_total++;
        _state = IRState::BOTH_BLOCKED;
        _pending_start = 0;
        return F("ENTRY");
    }

    String _complete_exit() {
        if (_count <= 0) {
            // No customer is inside, so this sequence is an underflow/noise
            // event. Keep both occupancy and the cumulative exits unchanged;
            // otherwise the dashboard falsely reports a customer leaving.
            _anomaly_negative++;
            _count = 0;
            _state = IRState::BOTH_BLOCKED;
            _pending_start = 0;
            return F("DISCARD");
        }
        _count--;
        _out_total++;
        _state = IRState::BOTH_BLOCKED;
        _pending_start = 0;
        return F("EXIT");
    }
};

// ===========================================================================
// DHT reader (type selected in NodeConfig.h)
// ===========================================================================
class DHTSensorReader {
public:
    DHTSensorReader(uint8_t pin, uint8_t sensor_type)
        : _dht(pin, sensor_type), _last_ms(0), _has_attempted(false),
          _has_temp(false), _has_hum(false), _t(0.0f), _h(0.0f) {}

    void begin() { _dht.begin(); }

    // Read no faster than every DHT_SAMPLE_INTERVAL_MS. Returns the latest
    // cached pair via out params. A failed new read never destroys a previous
    // valid pair; false means no valid pair has ever been obtained.
    bool read(uint32_t now_ms, float& out_t, float& out_h) {
        if (!_has_attempted || (uint32_t)(now_ms - _last_ms) >= DHT_SAMPLE_INTERVAL_MS) {
            _has_attempted = true;
            _last_ms = now_ms;

            float t = _dht.readTemperature();
            float h = _dht.readHumidity();
            // DHT library reports bus/read failures as NaN. Reject infinities
            // and physically implausible values as well, but keep the limits
            // broad enough for both DHT11 and DHT22 configurations.
            const bool valid = !isnan(t) && !isinf(t) &&
                               !isnan(h) && !isinf(h) &&
                               t >= -40.0f && t <= 80.0f &&
                               h >= 0.0f && h <= 100.0f;
            if (valid) {
                _t = t;
                _h = h;
                _has_temp = true;
                _has_hum = true;
            }
            // On failure, _t/_h remain the last valid cached pair.
        }
        out_t = _t;
        out_h = _h;
        return _has_temp && _has_hum;
    }

private:
    DHT      _dht;
    uint32_t _last_ms;
    bool     _has_attempted;
    bool     _has_temp, _has_hum;
    float    _t, _h;
};

// ===========================================================================
// ACS712 reader (fixed per-shop zero + additive fan-load measurement)
// ===========================================================================
// No boot-time auto-calibration is performed. The sensor's zero reference is
// a fixed raw ADC value selected in NodeConfig.h from SHOP_ID. While the fan
// is OFF, the reader displays the absolute shop baseline and remembers its raw
// operating point. While the fan is ON, it adds the absolute raw change from
// that fan-OFF point to the absolute shop baseline. The fixed sensor zero is
// never changed. Saturated ADC windows are rejected by the caller.
class ACS712Reader {
public:
    ACS712Reader(uint8_t pin,
                 float sensitivity_mv_per_a,
                 uint8_t oversample_count,
                 uint16_t sample_delay_ms,
                 float divider_ratio = 1.0f)
        : _pin(pin),
          _sens_mv_per_a(sensitivity_mv_per_a),
          _n(oversample_count > 0 ? oversample_count : 1),
          _delay_ms(sample_delay_ms),
          _divider(divider_ratio > 0.0f ? divider_ratio : 1.0f),
          _zero_raw((float)ACS712_ZERO_RAW_ADC),
          _last_ms(0),
          _has_attempted(false),
          _has_current(false),
          _last_attempt_valid(false),
          _saturated(false),
          _current_a(0.0f),
          _last_raw_avg(0.0f),
          _last_delta_raw(0.0f),
          _last_delta_sensor_mv(0.0f),
          _last_calculated_current_a(0.0f),
          _fan_level(-1),
          _fan_off_reference_raw(0.0f),
          _has_fan_off_reference(false),
          _last_base_current_a(0.0f),
          _last_fan_delta_current_a(0.0f),
          _has_diagnostic(false),
          _last_diag_ms(0) {}

    void begin() {
        analogReadResolution(ADC_RESOLUTION_BITS);
        analogSetPinAttenuation(_pin, ADC_11db);
        pinMode(_pin, INPUT);
        Serial.printf(
            "[NODE][ACS712] fixed zero ADC=%.1f (SHOP_ID=%d), sensitivity=%.1f mV/A, divider=%.4f; no boot calibration\n",
            _zero_raw, SHOP_ID, _sens_mv_per_a, _divider);
    }

    bool read(uint32_t now_ms, float& out_a) {
        if (!_has_attempted ||
            (uint32_t)(now_ms - _last_ms) >= ACS712_SAMPLE_INTERVAL_MS) {
            _has_attempted = true;
            _last_ms = now_ms;

            const float candidate_a = _sample_current_a();
            _last_attempt_valid = !_saturated &&
                                  !isnan(candidate_a) && !isinf(candidate_a);
            if (_last_attempt_valid) {
                _current_a = candidate_a;
                _has_current = true;
            }
        }
        out_a = _current_a;
        return _has_current;
    }

    // Keep the actually applied PWM level in sync with the measurement.
    // Level 0 refreshes the shop's operating baseline; levels 1..2 add the
    // absolute fan-load change to that baseline instead of allowing signed
    // ACS712 polarity to cancel the standing shop current.
    void setFanLevel(int8_t level) {
        _fan_level = (level >= 0 && level <= 2) ? level : -1;
    }

    bool last_read_valid() const { return _last_attempt_valid; }
    bool last_read_saturated() const { return _saturated; }
    float zero_reference_adc() const { return _zero_raw; }
    float fan_off_reference_adc() const { return _fan_off_reference_raw; }
    bool has_fan_off_reference() const { return _has_fan_off_reference; }
    float last_base_current_a() const { return _last_base_current_a; }
    float last_fan_delta_current_a() const { return _last_fan_delta_current_a; }
    float last_raw_average() const { return _last_raw_avg; }
    float last_delta_raw() const { return _last_delta_raw; }
    float last_delta_sensor_mv() const { return _last_delta_sensor_mv; }
    float last_calculated_current_a() const { return _last_calculated_current_a; }
    bool diagnostic_available() const { return _has_diagnostic; }

private:
    float _read_raw_average() {
        uint32_t sum = 0;
        _saturated = false;
        for (uint8_t i = 0; i < _n; ++i) {
            int sample = analogRead(_pin);
            if (sample < 0) sample = 0;
            if (sample <= ACS712_RAW_RAIL_LOW || sample >= ACS712_RAW_RAIL_HIGH) {
                _saturated = true;
            }
            sum += (uint32_t)sample;
            if (_delay_ms > 0) delay(_delay_ms);
        }
        _last_raw_avg = (float)sum / (float)_n;
        return _last_raw_avg;
    }

    float _sample_current_a() {
        if (!(_sens_mv_per_a > 0.0f) || isnan(_sens_mv_per_a) ||
            isinf(_sens_mv_per_a) || !(_divider > 0.0f)) {
            return NAN;
        }

        const float raw_avg = _read_raw_average();
        _has_diagnostic = true;
        _last_delta_raw = raw_avg - _zero_raw;

        // Convert raw ADC counts to amperes using the fixed, per-board zero.
        // This fixed zero is NEVER changed by fan state.
        const float amps_per_count =
            (((float)ADC_VREF_V / (float)ADC_MAX_VALUE) / _divider) /
            (_sens_mv_per_a / 1000.0f);
        const float fixed_zero_magnitude_a =
            fabsf(_last_delta_raw * amps_per_count);

        float base_current_a = fixed_zero_magnitude_a;
        float fan_delta_current_a = 0.0f;
        float current_a = fixed_zero_magnitude_a;

        if (_fan_level == 0) {
            // Fan OFF: preserve the real standing shop current as the
            // displayed value, and remember this raw level as the reference
            // from which the fan's additional load will be measured.
            // This is NOT zero calibration: _zero_raw remains untouched.
            if (!_saturated) {
                _fan_off_reference_raw = raw_avg;
                _has_fan_off_reference = true;
            }
        } else if (_fan_level > 0 && _has_fan_off_reference) {
            // Fan ON: use the magnitude of the fan-induced raw change and
            // ADD it to the magnitude of the fan-OFF shop baseline. This
            // prevents an opposite ACS712 polarity delta from subtracting
            // the fan load from the shop's standing current.
            const float off_delta_raw = _fan_off_reference_raw - _zero_raw;
            base_current_a = fabsf(off_delta_raw * amps_per_count);
            fan_delta_current_a =
                fabsf((raw_avg - _fan_off_reference_raw) * amps_per_count);
            if (base_current_a < ACS712_DEADBAND_A) base_current_a = 0.0f;
            if (fan_delta_current_a < ACS712_DEADBAND_A) fan_delta_current_a = 0.0f;
            current_a = base_current_a + fan_delta_current_a;
        }
        // If the fan state is unknown or no valid fan-OFF reference has been
        // observed yet, fall back to the fixed-zero absolute measurement.

        _last_base_current_a = base_current_a;
        _last_fan_delta_current_a = fan_delta_current_a;
        _last_delta_sensor_mv =
            (_last_delta_raw * ((float)ADC_VREF_V / (float)ADC_MAX_VALUE) /
             _divider) * 1000.0f;

        const uint32_t now = millis();
        if (_last_diag_ms == 0 || (uint32_t)(now - _last_diag_ms) >= 5000UL) {
            Serial.printf(
                "[NODE][ACS712][LIVE] raw_avg=%.2f zero_raw=%.1f delta_raw=%.2f off_ref=%.2f fan_level=%d base=%.3fA fan_delta=%.3fA total=%.3fA sensor_delta=%.2fmV sat=%u\n",
                _last_raw_avg, _zero_raw, _last_delta_raw,
                _fan_off_reference_raw, (int)_fan_level,
                base_current_a, fan_delta_current_a, current_a,
                _last_delta_sensor_mv, _saturated ? 1U : 0U);
            _last_diag_ms = now;
        }

        // In fan-OFF / fallback mode this applies to the complete measured
        // magnitude. In fan-ON mode each component has already had its own
        // deadband applied before addition.
        if ((_fan_level <= 0 || !_has_fan_off_reference) &&
            current_a < ACS712_DEADBAND_A) {
            current_a = 0.0f;
        }
        _last_calculated_current_a = current_a;
        return current_a;
    }

    uint8_t  _pin;
    float    _sens_mv_per_a;
    uint8_t  _n;
    uint16_t _delay_ms;
    float    _divider;
    float    _zero_raw;
    uint32_t _last_ms;
    bool     _has_attempted;
    bool     _has_current;
    bool     _last_attempt_valid;
    bool     _saturated;
    float    _current_a;
    float    _last_raw_avg;
    float    _last_delta_raw;
    float    _last_delta_sensor_mv;
    float    _last_calculated_current_a;
    int8_t   _fan_level;
    float    _fan_off_reference_raw;
    bool     _has_fan_off_reference;
    float    _last_base_current_a;
    float    _last_fan_delta_current_a;
    bool     _has_diagnostic;
    uint32_t _last_diag_ms;
};

// ===========================================================================
// MQ-135 reader  (raw ADC only; Shop 1 only)
// ===========================================================================
class MQ135Reader {
public:
    MQ135Reader(uint8_t pin)
        : _pin(pin), _power_on_ms(0), _last_ms(0),
          _warmup_started(false), _has_attempted(false), _has_value(false),
          _last_attempt_valid(false), _sampled_this_call(false),
          _last_read_at_rail(false), _adc(0) {}

    void begin() {
        analogReadResolution(ADC_RESOLUTION_BITS);
        analogSetPinAttenuation(_pin, ADC_11db);
        pinMode(_pin, INPUT);
        // Start the per-power-up stabilization timer when the sensor is
        // initialized. During this period read() returns false, so the packet
        // carries null rather than an unsettled ADC value.
        _power_on_ms = millis();
        _warmup_started = true;
        _has_attempted = false;
        _has_value = false;
        _last_attempt_valid = false;
        _sampled_this_call = false;
        _last_read_at_rail = false;
    }

    // Returns true once a post-warm-up raw ADC sample is available. Valid raw
    // values include the complete contract range [0..ADC_MAX_VALUE]. In
    // particular, 4095 is reported as an upper-rail observation rather than
    // silently discarded in favor of a stale lower reading.
    //
    // An out-of-range API result preserves the last good sample. An ADC-only
    // reader cannot reliably diagnose every disconnected/floating sensor.
    bool read(uint32_t now_ms, int32_t& out_adc) {
        _sampled_this_call = false;

        // Defensive fallback if a caller forgets begin(): start warm-up on the
        // first read instead of accepting an unconditioned sample.
        if (!_warmup_started) {
            _power_on_ms = now_ms;
            _warmup_started = true;
        }

        if ((uint32_t)(now_ms - _power_on_ms) < MQ135_WARMUP_MS) {
            _last_attempt_valid = false;
            out_adc = _adc;
            return false;
        }

        if (!_has_attempted ||
            (uint32_t)(now_ms - _last_ms) >= MQ135_SAMPLE_INTERVAL_MS) {
            _sampled_this_call = true;
            _has_attempted = true;
            _last_ms = now_ms;
            _last_read_at_rail = false;

            const int v = analogRead(_pin);
            _last_attempt_valid = (v >= 0 && v <= ADC_MAX_VALUE);
            if (_last_attempt_valid) {
                _adc = v;
                _has_value = true;
                _last_read_at_rail = (v == 0 || v == ADC_MAX_VALUE);
            }
        }

        out_adc = _adc;
        return _has_value;
    }

    // Status of the most recent sample attempt. read() may still return the
    // retained cached value when a later ADC API result is out of range.
    bool last_read_valid() const { return _last_attempt_valid; }

    // True only on a call that actually sampled the ADC, allowing the caller
    // to log rail observations once per sample rather than on every loop pass.
    bool sampled_this_call() const { return _sampled_this_call; }

    // A rail endpoint is still reported as raw ADC data (0 or 4095), but it
    // indicates clipping/possible electrical fault; it is not a calibrated
    // gas concentration and should be investigated on the hardware.
    bool last_read_at_rail() const { return _last_read_at_rail; }

private:
    uint8_t  _pin;
    uint32_t _power_on_ms;
    uint32_t _last_ms;
    bool     _warmup_started;
    bool     _has_attempted;
    bool     _has_value;
    bool     _last_attempt_valid;
    bool     _sampled_this_call;
    bool     _last_read_at_rail;
    int32_t  _adc;
};

#endif  // WSN_SENSOR_READINGS_H
