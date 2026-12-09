#!/bin/sh
# Standalone xrpld does not close ledgers on its own. This closes one every second
# so the local node behaves like Devnet (which closes every 3 to 5 seconds).
URL="${XRPL_RPC_URL:-http://127.0.0.1:5005}"
while true; do
  curl -s --noproxy '*' -o /dev/null -X POST "$URL" -d '{"method":"ledger_accept","params":[{}]}'
  sleep 1
done
