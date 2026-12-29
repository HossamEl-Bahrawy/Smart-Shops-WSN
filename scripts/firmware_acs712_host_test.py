#!/usr/bin/env python3
"""
firmware_acs712_host_test.py
============================
Host-side compile + behaviour test for the reworked ACS712Reader
(Smart_Shops_WSN2, 2026-10-22 ACS712-20A correction).

The Arduino toolchain is NOT available in this environment, so this script
compiles SensorReadings.h against a MINIMAL Arduino-API stub with g++ and
exercises the reader's arithmetic end to end:

  * sensitivity conversion: 100 mV/A (ACS712-20A), divider applied exactly once
  * fixed per-shop zero calibration and Shop-specific deadband
  * absolute fixed-zero current magnitude
  * fan-OFF shop baseline + absolute fan-load delta (added, never subtracted)
  * saturation (ADC rail) detection

This proves the C++ MEASUREMENT LOGIC, not the physical sensor accuracy.
Real-hardware verification remains a separate task (documented in the report).
"""

import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ARDUINO_STUB = r"""
#pragma once
#include <cstdint>
#include <cstdio>
#include <cmath>
#include <string>
extern uint32_t g_fake_raw;
extern uint32_t g_fake_ms;
inline void pinMode(int, int) {}
inline void delay(unsigned long) {}
inline void delayMicroseconds(unsigned int) {}
inline void analogReadResolution(int) {}
inline void analogSetPinAttenuation(int, int) {}
inline uint32_t analogReadMilliVolts(int) { return 0; }
inline int analogRead(int) { return (int)g_fake_raw; }
inline unsigned long millis() { return g_fake_ms; }
struct SerialClass {
    template <typename T> void print(T) {}
    template <typename T> void println(T) {}
    void printf(const char*, ...) {}
};
extern SerialClass Serial;
using String = std::string;
#define F(x) (x)
#define INPUT 1
#define INPUT_PULLUP 2
#define LOW 0
#define ADC_11db 3
inline int digitalRead(int) { return 1; }
using std::isnan;
using std::isinf;
"""

DHT_STUB = r"""
#pragma once
#include <cstdint>
#define DHT11 11
#define DHT22 22
class DHT {
public:
    DHT(uint8_t, uint8_t) {}
    void begin() {}
    float readTemperature() { return 0.0f; }
    float readHumidity() { return 0.0f; }
};
"""

TEST_MAIN = r"""
#include "NodeConfig.h"
#include "SensorReadings.h"
#include <cassert>
#include <cmath>
#include <cstdio>

uint32_t g_fake_raw = 0;
uint32_t g_fake_ms = 6000;
SerialClass Serial;

#if SHOP_ID == 1
static constexpr float EXPECTED_ZERO = 1948.4f;
#elif SHOP_ID == 2
static constexpr float EXPECTED_ZERO = 1998.6f;
#elif SHOP_ID == 3
static constexpr float EXPECTED_ZERO = 1918.6f;
#endif
#if SHOP_ID == 3
static constexpr float EXPECTED_DEADBAND = 0.01f;
#else
static constexpr float EXPECTED_DEADBAND = 0.05f;
#endif

static ACS712Reader make_reader() {
    return ACS712Reader(ACS712_PIN,
                        ACS712_VARIANT_SENSITIVITY_MV_PER_A,
                        ACS712_SAMPLES_PER_READING,
                        ACS712_SAMPLE_DELAY_MS,
                        ACS712_DIVIDER_RATIO);
}

int checks = 0;
#define CHECK(cond) do { checks++; if (!(cond)) { \
    printf("FAIL SHOP_ID=%d line %d: %s\n", SHOP_ID, __LINE__, #cond); return 1; } } while (0)

int main() {
    CHECK(ACS712_VARIANT_SENSITIVITY_MV_PER_A == 100.0f);
    CHECK(ACS712_DIVIDER_RATIO == 0.6667f);
    CHECK(fabsf(ACS712_ZERO_RAW_ADC - EXPECTED_ZERO) < 0.01f);

    // Fixed calibration is selected immediately; no boot sampling or plausibility gate.
    ACS712Reader r = make_reader();
    r.begin();
    r.setFanLevel(0);
    CHECK(fabsf(r.zero_reference_adc() - EXPECTED_ZERO) < 0.01f);

    float a = -99.0f;
    g_fake_raw = (uint32_t)lroundf(EXPECTED_ZERO);
    CHECK(r.read(1, a));
    CHECK(fabsf(a) < 0.02f);
    CHECK(r.last_read_valid());
    CHECK(r.diagnostic_available());
    CHECK(fabsf(r.last_raw_average() - (float)g_fake_raw) < 0.01f);
    CHECK(fabsf(r.last_delta_raw() - ((float)g_fake_raw - EXPECTED_ZERO)) < 0.01f);

    // A positive raw delta must produce positive current using divider exactly once.
    const float amps_per_count = (ADC_VREF_V / ADC_MAX_VALUE / ACS712_DIVIDER_RATIO) /
                                 (ACS712_VARIANT_SENSITIVITY_MV_PER_A / 1000.0f);
    g_fake_raw = (uint32_t)lroundf(EXPECTED_ZERO + (2.0f / amps_per_count));
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    CHECK(a > 1.95f && a < 2.05f);
    CHECK(fabsf(r.last_calculated_current_a() - a) < 1e-5f);
    CHECK(fabsf(r.last_delta_raw() - ((float)g_fake_raw - EXPECTED_ZERO)) < 0.01f);

    // Negative sensor polarity is reported as positive current magnitude.
    g_fake_raw = (uint32_t)lroundf(EXPECTED_ZERO - (1.5f / amps_per_count));
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    CHECK(a > 1.45f && a < 1.55f);

    // Shop-specific deadband suppresses only small residual raw-count noise.
    g_fake_raw = (uint32_t)lroundf(EXPECTED_ZERO + ((EXPECTED_DEADBAND * 0.5f) / amps_per_count));
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    CHECK(fabsf(a) < 1e-6f);

    g_fake_raw = (uint32_t)lroundf(EXPECTED_ZERO + (0.10f / amps_per_count));
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    CHECK(a > 0.07f);

    // Core regression: fan OFF shows the standing shop current. When the fan
    // turns ON and the raw ADC moves TOWARD the fixed zero (opposite signed
    // direction), the absolute fan delta is ADDED to the standing baseline.
    const float simulated_shop_baseline_a = 0.24f;
    const float simulated_fan_load_a = 0.17f;
    const uint32_t fan_off_raw = (uint32_t)lroundf(
        EXPECTED_ZERO - (simulated_shop_baseline_a / amps_per_count));
    g_fake_raw = fan_off_raw;
    r.setFanLevel(0);
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    const float measured_baseline_a = a;
    CHECK(measured_baseline_a > 0.22f && measured_baseline_a < 0.26f);
    CHECK(r.has_fan_off_reference());

    g_fake_raw = (uint32_t)lroundf(
        (float)fan_off_raw + (simulated_fan_load_a / amps_per_count));
    r.setFanLevel(2);
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    CHECK(a > measured_baseline_a + 0.14f);
    CHECK(a > 0.37f && a < 0.46f);
    CHECK(fabsf(r.last_base_current_a() - measured_baseline_a) < 0.02f);
    CHECK(r.last_fan_delta_current_a() > 0.14f);
    CHECK(fabsf(a - (r.last_base_current_a() +
                     r.last_fan_delta_current_a())) < 1e-5f);

    // Turning the fan OFF restores the standing baseline; it does not zero it.
    g_fake_raw = fan_off_raw;
    r.setFanLevel(0);
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    CHECK(fabsf(a - measured_baseline_a) < 0.02f);

    // ADC rail window is rejected and does not overwrite the last good cache.
    g_fake_raw = 4090;
    g_fake_ms += ACS712_SAMPLE_INTERVAL_MS;
    CHECK(r.read(g_fake_ms, a));
    CHECK(r.last_read_saturated());
    CHECK(!r.last_read_valid());
    CHECK(r.diagnostic_available());
    CHECK(fabsf(r.last_raw_average() - 4090.0f) < 0.01f);

    printf("OK: %d fixed-calibration checks passed for SHOP_ID=%d (raw zero %.1f)\n",
           checks, SHOP_ID, EXPECTED_ZERO);
    return 0;
}
"""


def main() -> int:
    stub_dir = tempfile.mkdtemp(prefix="acs712_fixed_stub_")
    for filename, content in (("Arduino.h", ARDUINO_STUB), ("DHT.h", DHT_STUB),
                              ("acs712_host_test.cpp", TEST_MAIN)):
        with open(os.path.join(stub_dir, filename), "w", encoding="utf-8") as f:
            f.write(content)

    all_ok = True
    for shop_id in (1, 2, 3):
        exe = os.path.join(stub_dir, f"acs712_host_test_shop{shop_id}")
        cmd = ["g++", "-std=gnu++17", "-Wall", "-Wextra", "-Wno-unused-parameter",
               f"-DSHOP_ID={shop_id}", "-I", stub_dir,
               "-I", os.path.join(ROOT, "ShopNode"),
               os.path.join(stub_dir, "acs712_host_test.cpp"), "-o", exe]
        compile_proc = subprocess.run(cmd, capture_output=True, text=True)
        if compile_proc.returncode != 0:
            print(f"SHOP {shop_id} COMPILE FAILED:\n" + compile_proc.stderr)
            return 2
        if compile_proc.stderr.strip():
            print(f"SHOP {shop_id} compile warnings:\n" + compile_proc.stderr)
        run = subprocess.run([exe], capture_output=True, text=True)
        print(run.stdout, end="")
        if run.returncode != 0:
            print(f"SHOP {shop_id} TEST FAILED:\n" + run.stderr)
            all_ok = False
    if not all_ok:
        return 3
    print("RESULT: fixed ACS712 calibration host tests PASSED for Shops 1, 2, and 3.")
    print("NOTE: host tests verify firmware arithmetic, not physical sensor accuracy.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
