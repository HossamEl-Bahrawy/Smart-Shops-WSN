#!/bin/bash
# test_http_integration.sh -- real-server HTTP integration test sequence.
#
# Starts against the actual backend (python app.py, not the Flask test
# client), exercises every telemetry + control-plane route over real HTTP
# with curl, and records every request/response pair as evidence.
#
# NOTE: every request is executed EXACTLY ONCE. The response body and HTTP
# status are captured from the same request, so "first insert" semantics
# are tested correctly (an earlier version of this script re-sent each
# request inside the status check, turning 201-first-inserts into
# 200-duplicates and producing false failures).
#
# Usage:  bash test_http_integration.sh [BASE_URL]
#         BASE_URL defaults to http://127.0.0.1:5000
#         (use http://<laptop-ip>:5000 from another LAN machine)

BASE="${1:-http://127.0.0.1:5000}"
PASS=0
FAIL=0

# req <METHOD> <PATH> [body] -> sets RESP_BODY and RESP_CODE
req() {
    local m="$1" p="$2" body="$3"
    local tmp
    if [ -n "$body" ]; then
        tmp=$(curl -s -w $'\n%{http_code}' -X "$m" "$BASE$p" \
              -H 'Content-Type: application/json' -d "$body")
    else
        tmp=$(curl -s -w $'\n%{http_code}' -X "$m" "$BASE$p")
    fi
    RESP_CODE=$(echo "$tmp" | tail -n1)
    RESP_BODY=$(echo "$tmp" | sed '$d')
}

expect() {  # expect <expected_code> <label>
    if [ "$RESP_CODE" = "$1" ]; then
        PASS=$((PASS+1)); echo "  [PASS] $2 (HTTP $RESP_CODE)"
    else
        FAIL=$((FAIL+1)); echo "  [FAIL] $2 (expected $1, got $RESP_CODE)"
        echo "         body: $RESP_BODY"
    fi
}

echo "==================================================================="
echo "WSN backend HTTP integration test -- $BASE"
echo "==================================================================="

echo "--- 1. Health check"
req GET /api/health
echo "$RESP_BODY"
expect 200 "GET /api/health"

echo "--- 2. Valid Shop 1 reading (contract §4 example 1) -> 201"
req POST /api/readings '{"shop_id":1,"sequence_number":4201,"timestamp":1762836420,"customers":3,"current_a":1.234,"power_w":14.808,"temperature_c":24.6,"humidity_pct":51.2,"mq135_raw_adc":1823,"fan_level":null}'
echo "$RESP_BODY"
expect 201 "first insert of (1,4201)"

echo "--- 3. Same reading again (duplicate) -> 200"
req POST /api/readings '{"shop_id":1,"sequence_number":4201,"timestamp":1762836420,"customers":3,"current_a":1.234,"power_w":14.808,"temperature_c":24.6,"humidity_pct":51.2,"mq135_raw_adc":1823,"fan_level":null}'
echo "$RESP_BODY"
expect 200 "duplicate reading idempotent"

echo "--- 4. Shop 2 unsynced all-null packet (contract §4 example 2) -> 201"
req POST /api/readings '{"shop_id":2,"sequence_number":7,"timestamp":0,"customers":0,"current_a":0.512,"power_w":null,"temperature_c":null,"humidity_pct":null,"mq135_raw_adc":null,"fan_level":null}'
echo "$RESP_BODY"
expect 201 "shop2 nulls + timestamp=0 accepted"

echo "--- 5. Shop 2 with mq135 populated (semantic error) -> 422"
req POST /api/readings '{"shop_id":2,"sequence_number":7,"timestamp":0,"customers":0,"current_a":0.5,"power_w":null,"temperature_c":null,"humidity_pct":null,"mq135_raw_adc":1500,"fan_level":null}'
echo "$RESP_BODY"
expect 422 "shop2 + mq135 rejected"

echo "--- 6. Missing required field (fan_level) -> 400"
req POST /api/readings '{"shop_id":1,"sequence_number":8,"timestamp":0,"customers":0,"current_a":null,"power_w":null,"temperature_c":null,"humidity_pct":null,"mq135_raw_adc":100}'
echo "$RESP_BODY"
expect 400 "missing fan_level -> 400"

echo "--- 7. Wrong field type (customers as string) -> 422"
req POST /api/readings '{"shop_id":1,"sequence_number":9,"timestamp":0,"customers":"three","current_a":null,"power_w":null,"temperature_c":null,"humidity_pct":null,"mq135_raw_adc":100,"fan_level":null}'
echo "$RESP_BODY"
expect 422 "customers as string -> 422"

echo "--- 8. Invalid content type -> 400"
RESP_CODE=$(curl -s -o /tmp/ct_body.txt -w "%{http_code}" -X POST "$BASE/api/readings" -H 'Content-Type: text/plain' -d 'garbage')
RESP_BODY=$(cat /tmp/ct_body.txt)
echo "$RESP_BODY"
expect 400 "text/plain body -> 400"

echo "--- 9. Valid node status -> 201"
req POST /api/node_status '{"shop_id":1,"status":"ONLINE","event_at":1762836420}'
echo "$RESP_BODY"
expect 201 "ONLINE status first insert"

echo "--- 10. Same status again -> 200 (idempotency identity shop_id+status+event_at)"
req POST /api/node_status '{"shop_id":1,"status":"ONLINE","event_at":1762836420}'
echo "$RESP_BODY"
expect 200 "duplicate status idempotent"

echo "--- 11. Create fan command (dashboard) -> 201"
req POST /api/control/commands '{"shop_id":1,"command_type":"SET_FAN_LEVEL","fan_level":2}'
echo "$RESP_BODY"
expect 201 "create command"
CMD_ID=$(echo "$RESP_BODY" | python3 -c "import sys,json; print(json.load(sys.stdin)['command_id'])")
echo "  created command_id=$CMD_ID"

echo "--- 12. Gateway polls /next -> 200 + command payload (expect $CMD_ID)"
req POST /api/control/commands/next '{"gateway_id":"gw-01"}'
echo "$RESP_BODY"
expect 200 "poll next returns command"
echo "$RESP_BODY" | grep -q "$CMD_ID" && echo "  [PASS] polled command_id matches created" && PASS=$((PASS+1)) || { echo "  [FAIL] polled command_id mismatch"; FAIL=$((FAIL+1)); }

echo "--- 13. Gateway polls again -> 204 (no pending)"
req POST /api/control/commands/next '{"gateway_id":"gw-01"}'
expect 204 "empty queue -> 204"

echo "--- 14. Gateway posts EXECUTED result -> 201"
req POST /api/control/commands/result "{\"command_id\":\"$CMD_ID\",\"shop_id\":1,\"status\":\"EXECUTED\",\"applied_fan_level\":2,\"error\":\"\",\"executed_at\":1762836425}"
echo "$RESP_BODY"
expect 201 "EXECUTED result first insert"

echo "--- 15. Same result again (idempotent) -> 200"
req POST /api/control/commands/result "{\"command_id\":\"$CMD_ID\",\"shop_id\":1,\"status\":\"EXECUTED\",\"applied_fan_level\":2,\"error\":\"\",\"executed_at\":1762836425}"
echo "$RESP_BODY"
expect 200 "duplicate result idempotent"

echo "--- 16. Result with wrong shop_id -> 422"
req POST /api/control/commands/result "{\"command_id\":\"$CMD_ID\",\"shop_id\":2,\"status\":\"EXECUTED\",\"applied_fan_level\":2,\"error\":\"\",\"executed_at\":1762836425}"
echo "$RESP_BODY"
expect 422 "shop mismatch -> 422"

echo "--- 17. Result for unknown command -> 404"
req POST /api/control/commands/result '{"command_id":"cmd-does-not-exist","shop_id":1,"status":"FAILED","applied_fan_level":null,"error":"INVALID_LEVEL","executed_at":1762836425}'
echo "$RESP_BODY"
expect 404 "unknown command -> 404"

echo "--- 18. List commands + shop fan state"
req GET /api/control/commands
echo "$RESP_BODY" | python3 -m json.tool | head -22
req GET /api/control/state/1
echo "$RESP_BODY"
expect 200 "GET /api/control/state/1"

echo "--- 19. Query endpoints"
req GET /api/data/1/latest
echo "$RESP_BODY"
expect 200 "GET latest shop 1"

echo "==================================================================="
echo "HTTP integration: PASS=$PASS FAIL=$FAIL"
echo "==================================================================="
[ "$FAIL" -eq 0 ]
