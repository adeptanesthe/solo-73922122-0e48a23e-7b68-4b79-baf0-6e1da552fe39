#!/usr/bin/env bash
#
# End-to-end API walk-through demonstrating a LATE slash:
#
#   block 10  -> deposit a synthetic stake of 10,000 units
#   block 12  -> the validator faults (no on-chain record exists yet)
#   block 13  -> the operator enters a partial-unstake request for 4,000
#                (payable at block 18); the funds are now "waiting for payout"
#   block 14  -> the fault is first registered as a 10% slash. Because the
#                unstake was applied AFTER the fault block, the pending 4,000
#                still counted as staked at the fault and is clawed first:
#                1,000 comes out of the pending ticket, the staked 6,000
#                is untouched.  => late slash reduces the principal payable.
#   block 17  -> early payout is rejected (payable block is 18)
#   block 18  -> the ticket pays the remaining 3,000, exactly once
#
# Also shown: idempotent same-content re-report, changed-report rejection,
# and the fault+1..fault+5 registration window.
#
# Usage:  ./scripts/demo.sh                 # default http://127.0.0.1:8000
#         BASE_URL=http://host:8000 ./scripts/demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
CURL=(curl -sS --fail-with-body)

say()  { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
post() { # $1 = path, $2 = json body
  "${CURL[@]}" -X POST -H 'Content-Type: application/json' -d "$2" "$BASE_URL$1"
}
get()  { "${CURL[@]}" "$BASE_URL$1"; }

if command -v jq >/dev/null 2>&1; then
  j() { jq .; }
else
  j() { cat; }
fi

say "0. health check"
get /health | j

say "1. advance chain to block 10"
post /blocks/advance '{"to_block": 10}' | j

say "2. register a synthetic stake: 10000 minimum token units (effective at block 10)"
STAKE_JSON=$(post /stakes '{"amount": 10000}')
echo "$STAKE_JSON" | j
STAKE_ID=$(echo "$STAKE_JSON" | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

say "3. advance to block 12 -- the validator faults here (nothing is submitted yet)"
post /blocks/advance '{"to_block": 12}' | j

say "4. block 13: operator applies for a PARTIAL unstake of 4000 (exits staking now, payable at block 18)"
post /blocks/advance '{"to_block": 13}' | j
UNSTAKE_JSON=$(post /unstakes "$(printf '{"stake_id": %d, "amount": 4000}' "$STAKE_ID")")
echo "$UNSTAKE_JSON" | j
UNSTAKE_ID=$(echo "$UNSTAKE_JSON" | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

say "5. block 14: LATE slash registration -- slash SL-001, fault_block=12, 10 percent"
post /blocks/advance '{"to_block": 14}' | j
post /slashes "$(printf '{"slash_uid": "SL-001", "fault_block": 12, "percent": 10}')" | j

say "6. inspect the unstake ticket: pending_pay dropped 4000 -> 3000 (principal clawed while waiting)"
get "/unstakes/$UNSTAKE_ID" | j

say "7. inspect the stake: staking balance stays 6000 (pending ticket absorbed the whole slash)"
get /stakes | j

say "8. block 17: attempt EARLY payout -> rejected, balances unchanged"
post /blocks/advance '{"to_block": 17}' | j
post "/unstakes/$UNSTAKE_ID/pay" '{}' | j || true
get "/unstakes/$UNSTAKE_ID" | j

say "9. block 18: payout succeeds with the reduced amount 3000"
post /blocks/advance '{"to_block": 18}' | j
post "/unstakes/$UNSTAKE_ID/pay" '{}' | j

say "10. paying the same ticket a second time is rejected (single payout rule)"
post "/unstakes/$UNSTAKE_ID/pay" '{}' | j || true

say "11. re-report slash SL-001 with the SAME content -> original result is returned"
post /slashes '{"slash_uid": "SL-001", "fault_block": 12, "percent": 10}' | j

say "12. re-report slash SL-001 with DIFFERENT content -> rejected"
post /slashes '{"slash_uid": "SL-001", "fault_block": 12, "percent": 20}' | j || true

say "13. new slash outside the fault+1..fault+5 window -> rejected (fault 12, now block 18 = +6)"
post /slashes '{"slash_uid": "SL-LATE", "fault_block": 12, "percent": 10}' | j || true

say "14. final ledger state"
get /state | j
get /slashes | j

cat <<'EOF'

Expected key numbers:
  slash SL-001 total_slashed      = 1000   (base 10000 * 10%, floor)
    from_pending (unstake ticket) = 1000
    from_staked                   = 0
  unstake ticket pending_pay      = 4000 -> 3000
  actual payout at block 18       = 3000   (not the original 4000)
  staking balance of the stake    = 6000 throughout
EOF
