#!/bin/sh
# One command to confirm the plan's open points on public XRPL Devnet.
# Creates a private virtualenv, sends only test transactions from throwaway
# wallets, stores nothing. Takes about two minutes.
#
#   sh scripts/devnet_check.sh
set -eu
cd "$(dirname "$0")/.."
# xrpl-py needs Python 3.10 or newer; macOS ships 3.9 as python3. Pick the first one that fits.
ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; }
PY=""
for candidate in ${PYTHON:-} python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$candidate" >/dev/null 2>&1 && ok "$candidate"; then PY="$candidate"; break; fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10 or newer is required and none was found." >&2
  echo "On macOS:  brew install python@3.12   then run this script again." >&2
  echo "Without Homebrew: install Python from https://www.python.org/downloads/" >&2
  exit 1
fi
# A .venv made with an older Python cannot install the dependencies: rebuild it.
if [ -d .venv ] && ! ok .venv/bin/python; then
  echo "Rebuilding .venv (it was made with a Python older than 3.10)"
  "$PY" -m venv --clear .venv
fi
[ -d .venv ] || "$PY" -m venv .venv
echo "Using $(.venv/bin/python --version)"
.venv/bin/pip install -q -r requirements.txt
echo "=== 1/2 amendments on Devnet ==="
.venv/bin/python scripts/check_amendments.py || true
echo
echo "=== 2/2 vault, batch and escrow checks on Devnet ==="
XRPL_NETWORK=devnet XRPL_RPC_URL= .venv/bin/python scripts/verify_vault.py
