#!/bin/bash
# build_firmware.sh -- reproducible firmware build (Arduino IDE 2.3.8 compatible).
#
# Reproduces the audit build on Linux/macOS using arduino-cli. The same
# sources compile unchanged in Arduino IDE 2.3.8 on Windows 11 (see
# README.md for the IDE procedure).
#
# Requirements:
#   arduino-cli >= 1.5.1
#   esp32 core 3.3.12        (arduino-cli core install esp32:esp32@3.3.12)
#   ArduinoJson 7.4.3        (arduino-cli lib install "ArduinoJson@7.4.3")
#   DHT sensor library 1.4.7 (arduino-cli lib install "DHT sensor library@1.4.7")
#   Adafruit Unified Sensor 1.1.15
#
# Usage:
#   bash build_firmware.sh            # all 4 builds (SHOP_ID 1/2/3 + gateway)
#   bash build_firmware.sh gateway    # gateway only
#   bash build_firmware.sh node 2     # ShopNode with SHOP_ID=2 only

set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
FQBN="esp32:esp32:esp32s3"
LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"

run_build() {  # run_build <sketch_dir> <extra_flags> <label> <logfile>
    local sketch="$1" extra="$2" label="$3" logfile="$4"
    echo "=== Building $label ==="
    arduino-cli compile --fqbn "$FQBN" $extra "$sketch" 2>&1 | tee "$logfile"
    if [ "${PIPESTATUS[0]}" -eq 0 ]; then
        echo "=== $label: BUILD PASS ==="
        return 0
    fi
    echo "=== $label: BUILD FAIL ==="
    return 1
}

TARGET="${1:-all}"
PASS=0; FAIL=0

if [ "$TARGET" = "all" ] || [ "$TARGET" = "node" ]; then
    for SID in 1 2 3; do
        if [ "$TARGET" = "node" ] && [ -n "${2:-}" ] && [ "$2" != "$SID" ]; then
            continue
        fi
        if run_build "$PROJECT_DIR/ShopNode" "--build-property \"compiler.cpp.extra_flags=-DSHOP_ID=$SID\"" \
             "ShopNode SHOP_ID=$SID" "$LOG_DIR/compile_shopnode_$SID.txt"; then
            PASS=$((PASS+1)); else FAIL=$((FAIL+1));
        fi
    done
fi

if [ "$TARGET" = "all" ] || [ "$TARGET" = "gateway" ]; then
    if run_build "$PROJECT_DIR/CentralGateway" "" "CentralGateway" "$LOG_DIR/compile_gateway.txt"; then
        PASS=$((PASS+1)); else FAIL=$((FAIL+1));
    fi
fi

echo
echo "BUILD SUMMARY: PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
