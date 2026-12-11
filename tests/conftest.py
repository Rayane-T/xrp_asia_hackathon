import os
from pathlib import Path

# Short expiry windows so the ledger tests can watch a real expiry in seconds.
os.environ.setdefault("RULES_PATH", str(Path(__file__).parent / "rules_fast.yaml"))
# GDACS is evidence beside a reading and is asked over the network: silent unless a test gives it a transport.
os.environ.setdefault("GDACS_URL", "")
