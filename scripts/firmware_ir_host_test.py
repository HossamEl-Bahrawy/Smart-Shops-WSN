#!/usr/bin/env python3
"""Host-side regression test for the ShopNode two-beam IR counter.

Compiles the real SensorReadings.h with a tiny Arduino API stub, then drives
active-LOW IR inputs through the real directional state machine. This checks
that an EXIT sequence at zero occupancy is discarded without incrementing the
cumulative people_out_total value, while a valid EXIT is counted normally.
"""

from __future__ import annotations

import os
import subprocess
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ARDUINO_STUB = r"""
#pragma once
#include <cstdint>
#include <cstdio>
#include <cmath>
extern int g_pin_values[64];
extern uint32_t g_fake_ms;
inline void pinMode(int, int) {}
inline int digitalRead(int pin) { return g_pin_values[pin]; }
inline void delay(unsigned long) {}
inline void delayMicroseconds(unsigned int) {}
inline void analogReadResolution(int) {}
inline void analogSetPinAttenuation(int, int) {}
inline uint32_t analogReadMilliVolts(int) { return 0; }
inline int analogRead(int) { return 0; }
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
#define HIGH 1
#define ADC_11db 3
using std::isnan;
using std::isinf;
""".replace("#include <cstdio>", "#include <cstdio>\n#include <string>")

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
#include <cstdio>
#include <string>

int g_pin_values[64];
uint32_t g_fake_ms = 0;
SerialClass Serial;

static void set_beams(bool ir1_blocked, bool ir2_blocked) {
    // The installed IR modules are active-LOW.
    g_pin_values[IR1_PIN] = ir1_blocked ? LOW : HIGH;
    g_pin_values[IR2_PIN] = ir2_blocked ? LOW : HIGH;
}

static String poll(IRDirectionalCounter& counter, uint32_t at_ms,
                   bool ir1_blocked, bool ir2_blocked) {
    g_fake_ms = at_ms;
    set_beams(ir1_blocked, ir2_blocked);
    return counter.tick(at_ms);
}

int main() {
    for (int& value : g_pin_values) value = HIGH;
    IRDirectionalCounter counter(IR1_PIN, IR2_PIN,
                                 IR_DEBOUNCE_MS,
                                 IR_INCOMPLETE_TIMEOUT_MS,
                                 IR_SIMULTANEOUS_WINDOW_MS);
    counter.begin();

    // An exit-direction sequence with zero customers is discarded.
    assert(poll(counter, 0, false, false) == "NOOP");
    assert(poll(counter, 100, false, true) == "PENDING");
    assert(poll(counter, 200, true, true) == "DISCARD");
    assert(counter.count() == 0);
    assert(counter.outTotal() == 0);
    assert(poll(counter, 300, false, false) == "CLEAR");

    // Add one customer using the entry direction.
    assert(poll(counter, 600, true, false) == "PENDING");
    assert(poll(counter, 700, true, true) == "ENTRY");
    assert(counter.count() == 1);
    assert(counter.inTotal() == 1);
    assert(poll(counter, 800, false, false) == "CLEAR");

    // A real exit decrements occupancy and increments the out total once.
    assert(poll(counter, 1100, false, true) == "PENDING");
    assert(poll(counter, 1200, true, true) == "EXIT");
    assert(counter.count() == 0);
    assert(counter.outTotal() == 1);
    assert(poll(counter, 1300, false, false) == "CLEAR");

    // Another underflow attempt must not inflate the dashboard exit total.
    assert(poll(counter, 1600, false, true) == "PENDING");
    assert(poll(counter, 1700, true, true) == "DISCARD");
    assert(counter.count() == 0);
    assert(counter.outTotal() == 1);

    std::puts("PASS: IR counter prevents false customer exits at zero occupancy");
    return 0;
}
"""


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="wsn_ir_host_test_") as tmp:
        for name, content in (("Arduino.h", ARDUINO_STUB),
                              ("DHT.h", DHT_STUB),
                              ("ir_host_test.cpp", TEST_MAIN)):
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                f.write(content)

        exe = os.path.join(tmp, "ir_host_test")
        cmd = [
            "g++", "-std=gnu++17", "-Wall", "-Wextra", "-Wno-unused-parameter",
            f"-I{tmp}", f"-I{os.path.join(ROOT, 'ShopNode')}",
            os.path.join(tmp, "ir_host_test.cpp"), "-o", exe,
        ]
        compiled = subprocess.run(cmd, text=True, capture_output=True)
        if compiled.returncode:
            print(compiled.stdout)
            print(compiled.stderr)
            return compiled.returncode

        result = subprocess.run([exe], text=True, capture_output=True)
        print(result.stdout, end="")
        if result.returncode:
            print(result.stderr)
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
