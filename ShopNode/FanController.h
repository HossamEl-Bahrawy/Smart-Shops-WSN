/*
 * FanController.h  --  PWM fan driver for ShopNode.ino.
 *
 * Drives a DC fan through a MOSFET (the ESP32 GPIO cannot drive the fan
 * directly). The GPIO is connected to the MOSFET gate; the MOSFET switches
 * the fan's low side. The fan's positive supply comes from a separate
 * DC source matched to the fan's rated voltage.
 *
 * Uses the Arduino-ESP32 Core v3.x LEDC API:
 *   ledcAttach(pin, freq, resolution);
 *   ledcWrite(pin, duty_value);
 * This API replaced the v2.x ledcSetup/ledcAttachPin/ledcWrite(channel, ...)
 * family. Do NOT mix this code with v2.x LEDC examples -- the function
 * signatures and channel model are incompatible.
 *
 * Fan-level semantics (consistent across firmware, API, documentation, and
 * Dashboard):
 *   0 = OFF      -> PWM duty = 0%        (fan physically off)
 *   1 = MEDIUM   -> PWM duty ~66%       (placeholder; verify on hardware)
 *   2 = HIGH     -> PWM duty 100%       (full on)
 *
 * The duty-cycle values are configurable in NodeConfig.h (FAN_DUTY_OFF,
 * FAN_DUTY_MEDIUM, FAN_DUTY_HIGH) -- all in 0..(2^resolution)-1.
 * They are NOT guaranteed to produce equivalent physical fan speeds;
 * verify the actual fan's behavior and minimum operating duty cycle on
 * the real hardware. Confirm the MEDIUM setting reliably starts the fan.
 *
 * Hardware requirements (NOT optional):
 *   - The fan's positive supply must match the fan's rated voltage.
 *   - The MOSFET must be rated for the fan's stall current, not just its
 *     running current.
 *   - The MOSFET's gate must be compatible with a 3.3 V logic-level drive
 *     (e.g., IRLZ44N, IRL540, AO3400 -- NOT a standard IRF540 which needs
 *     > 4 V gate drive).
 *   - The MOSFET gate must have a series resistor (typically 220 ohm) and
 *     a 10 kohm pull-down at the gate to keep the fan off during boot.
 *   - The fan supply ground MUST be tied to the ESP32 ground.
 *   - A flyback diode (1N4007 or similar) is required across the fan
 *     terminals if the fan is brushed DC. Brushless PC fans generally do
 *     not need a flyback diode but DO need a bulk decoupling capacitor
 *     (e.g., 100 uF) near the fan's positive terminal.
 *
 * NEVER power the fan from an ESP32 GPIO or from the ESP32's 3.3 V / 5 V
 * onboard regulator. The onboard regulator cannot supply the current and
 * the board will brown out.
 */

#pragma once
#ifndef WSN_FAN_CONTROLLER_H
#define WSN_FAN_CONTROLLER_H

#include <Arduino.h>

class FanController {
public:
    // Construct with the gate-drive GPIO and the three supported duty values
    // (already in raw LEDC counts, 0..(2^resolution)-1).
    FanController(uint8_t  gate_pin,
                  uint16_t duty_off,
                  uint16_t duty_medium,
                  uint16_t duty_high,
                  uint32_t pwm_freq_hz,
                  uint8_t  pwm_resolution_bits,
                  bool     medium_startup_boost_enabled,
                  uint16_t startup_boost_duty,
                  uint32_t startup_boost_ms)
        : _pin(gate_pin),
          _duty_off(duty_off),
          _duty_medium(duty_medium),
          _duty_high(duty_high),
          _freq(pwm_freq_hz),
          _res(pwm_resolution_bits),
          _medium_startup_boost_enabled(medium_startup_boost_enabled),
          _startup_boost_duty(startup_boost_duty),
          _startup_boost_ms(startup_boost_ms),
          _boost_active(false),
          _boost_target_duty(0),
          _boost_until_ms(0),
          _applied_level(-1),     // unknown / not yet set
          _attached(false)
        {}

    // Initialize the LEDC channel and apply fan-off at boot.
    void begin() {
        // Arduino-ESP32 v3.x LEDC API (channel-less). Returns true on
        // success. ledcAttach() configures the pin as a PWM output
        // automatically; no separate pinMode() needed.
        bool ok = ledcAttach(_pin, _freq, _res);
        _attached = ok;
        if (!ok) {
            Serial.println(F("[FAN][INIT] ledcAttach FAILED -- PWM output unavailable"));
            return;
        }
        // Apply OFF at boot so the fan is never unexpectedly spinning at
        // boot time, before any command has been received.
        applyLevel(0);
        Serial.printf("[FAN][INIT] attached pin=%u freq=%lu Hz res=%u bits; duty off=%u med=%u high=%u\n",
                      (unsigned)_pin, (unsigned long)_freq, (unsigned)_res,
                      (unsigned)_duty_off, (unsigned)_duty_medium,
                      (unsigned)_duty_high);
    }

    // Convert a fan_level (0..2) to a PWM duty cycle and write it.
    // On configured shops, OFF -> MEDIUM gets a short HIGH-duty kick so
    // the fan can overcome startup/stiction torque, then tick() restores
    // the requested MEDIUM duty. This is non-blocking.
    // Returns the logical applied level on success, or -1 on failure.
    int8_t applyLevel(int8_t requested_level) {
        if (!_attached) {
            Serial.println(F("[FAN][APPLY] not attached -- ignoring request"));
            return -1;
        }
        uint16_t duty;
        int8_t   applied;
        switch (requested_level) {
            case 0:  duty = _duty_off;    applied = 0; break;
            case 1:  duty = _duty_medium; applied = 1; break;
            case 2:  duty = _duty_high;   applied = 2; break;
            default:
                Serial.printf("[FAN][APPLY] out-of-range level %d -- rejected\n", (int)requested_level);
                return -1;
        }

        // A repeated MEDIUM command during an active kick must not cancel
        // or restart the timer. The logical level is already MEDIUM.
        if (_boost_active && requested_level == _applied_level) {
            Serial.printf("[FAN][BOOST] already active; keeping startup duty=%u\n",
                          (unsigned)_startup_boost_duty);
            return _applied_level;
        }

        // Any different command supersedes the temporary startup boost.
        _boost_active = false;
        int8_t previous_level = _applied_level;
        _applied_level = applied;

        if (_medium_startup_boost_enabled &&
            previous_level == 0 && requested_level == 1 &&
            _startup_boost_ms > 0) {
            ledcWrite(_pin, _startup_boost_duty);
            _boost_target_duty = duty;
            _boost_until_ms = millis() + _startup_boost_ms;
            _boost_active = true;
            Serial.printf("[FAN][BOOST] OFF->MEDIUM: startup duty=%u for %lu ms; then MEDIUM duty=%u\n",
                          (unsigned)_startup_boost_duty,
                          (unsigned long)_startup_boost_ms,
                          (unsigned)duty);
        } else {
            ledcWrite(_pin, duty);
            Serial.printf("[FAN][APPLY] level=%d duty=%u/%u\n",
                          (int)applied, (unsigned)duty,
                          (unsigned)((1UL << _res) - 1));
        }
        return applied;
    }

    // Call frequently from loop(). Restores the requested MEDIUM duty after
    // the startup boost expires; uses wrap-safe millis() time comparison.
    void tick(uint32_t now_ms) {
        if (!_attached || !_boost_active) return;
        if ((int32_t)(now_ms - _boost_until_ms) < 0) return;

        ledcWrite(_pin, _boost_target_duty);
        _boost_active = false;
        Serial.printf("[FAN][BOOST] complete; restored level=%d duty=%u\n",
                      (int)_applied_level, (unsigned)_boost_target_duty);
    }

    // Read back the last successfully-applied level (the software-applied
    // state). This is NOT the physical fan speed -- the ESP32 has no way
    // to measure the fan's actual rotation without additional hardware
    // (e.g., a tachometer input). Returns -1 if no level has been applied.
    int8_t appliedLevel() const { return _applied_level; }

    bool isAttached() const { return _attached; }

private:
    uint8_t  _pin;
    uint16_t _duty_off, _duty_medium, _duty_high;
    uint32_t _freq;
    uint8_t  _res;
    bool     _medium_startup_boost_enabled;
    uint16_t _startup_boost_duty;
    uint32_t _startup_boost_ms;
    bool     _boost_active;
    uint16_t _boost_target_duty;
    uint32_t _boost_until_ms;
    int8_t   _applied_level;
    bool     _attached;
};

#endif  // WSN_FAN_CONTROLLER_H
