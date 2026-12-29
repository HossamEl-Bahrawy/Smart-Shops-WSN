#!/bin/bash
# test_control_routes.sh
# Minimal curl-based test sequence for the new control-plane routes.
# Run AFTER starting wsn_flask_reference.py on the laptop.

set -e
BASE="http://127.0.0.1:5000"

echo "--- 1. Health check ---"
curl -s "$BASE/api/health"
echo

echo "--- 2. Create a fan-control command for Shop 1, level 2 (MEDIUM) ---"
curl -s -X POST "$BASE/api/control/commands" \
  -H 'Content-Type: application/json' \
  -d '{"shop_id":1,"command_type":"SET_FAN_LEVEL","fan_level":2}'
echo

echo "--- 3. Gateway polls for the next command (should get cmd-000001) ---"
curl -s -X POST "$BASE/api/control/commands/next" \
  -H 'Content-Type: application/json' \
  -d '{"gateway_id":"gw-01"}'
echo

echo "--- 4. Gateway polls again (should be 204 No Content -- command already DISPATCHED) ---"
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "$BASE/api/control/commands/next" \
  -H 'Content-Type: application/json' \
  -d '{"gateway_id":"gw-01"}')
echo "Got HTTP $HTTP_CODE (expected 204)"

echo "--- 5. Gateway posts the EXECUTED result ---"
curl -s -X POST "$BASE/api/control/commands/result" \
  -H 'Content-Type: application/json' \
  -d '{"command_id":"cmd-000001","shop_id":1,"status":"EXECUTED","applied_fan_level":2,"error":"","executed_at":1762836425}'
echo

echo "--- 6. Gateway posts the SAME result again (should be 200 OK idempotent) ---"
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "$BASE/api/control/commands/result" \
  -H 'Content-Type: application/json' \
  -d '{"command_id":"cmd-000001","shop_id":1,"status":"EXECUTED","applied_fan_level":2,"error":"","executed_at":1762836425}')
echo "Got HTTP $HTTP_CODE (expected 200)"

echo "--- 7. List all commands ---"
curl -s "$BASE/api/control/commands"
echo

echo "--- 8. Get Shop 1 fan state (last_confirmed_fan_level should be 2) ---"
curl -s "$BASE/api/control/state/1"
echo

echo "--- 9. Post a result with a wrong shop_id (should be 422) ---"
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "$BASE/api/control/commands/result" \
  -H 'Content-Type: application/json' \
  -d '{"command_id":"cmd-000001","shop_id":2,"status":"EXECUTED","applied_fan_level":2,"error":"","executed_at":1762836425}')
echo "Got HTTP $HTTP_CODE (expected 422 -- shop_id mismatch)"

echo "--- 10. Post a result for a non-existent command_id (should be 404) ---"
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "$BASE/api/control/commands/result" \
  -H 'Content-Type: application/json' \
  -d '{"command_id":"cmd-does-not-exist","shop_id":1,"status":"FAILED","applied_fan_level":null,"error":"INVALID_LEVEL","executed_at":1762836425}')
echo "Got HTTP $HTTP_CODE (expected 404)"

echo
echo "All control-plane tests completed. Verify each step returned the expected code."
