import os
from pathlib import Path

# Short expiry windows so the ledger tests can watch a real expiry in seconds.
os.environ.setdefault("RULES_PATH", str(Path(__file__).parent / "rules_fast.yaml"))
