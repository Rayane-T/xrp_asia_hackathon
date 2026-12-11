"""Settings, read once from the environment. No secret has a default value."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEVNET_RPC = "https://s.devnet.rippletest.net:51234"
LOCAL_RPC = "http://127.0.0.1:5005"


def _load_dotenv() -> None:
    """Minimal .env reader so scripts work outside docker compose."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()


@dataclass(frozen=True)
class Settings:
    network: str  # "devnet" or "local"
    rpc_url: str
    database_url: str
    secrets_key: str  # Fernet key; encrypts seeds and preimages at rest
    keystore_path: Path
    pool_mode: str  # "vault" or "direct" (fallback without the vault)
    batch_mode: str  # auto | atomic | escrows | off (see app/disburse/batch.py)
    batch_wave: int  # Batches a layer sends before waiting for the ledger; 1 is one at a time
    layers_parallel: bool  # the donor layers create their escrows at the same time
    demo_mode: bool
    explorer: str
    registry_salt: str
    rules_path: Path


def _database_url() -> str:
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    user, password = os.environ.get("APP_DB_USER"), os.environ.get("APP_DB_PASSWORD")
    if not (user and password):
        return ""
    host = os.environ.get("DB_HOST", "127.0.0.1")
    port = os.environ.get("DB_PORT", "5432")
    return f"postgresql://{user}:{password}@{host}:{port}/{os.environ.get('POSTGRES_DB', 'relief')}"


def get_settings() -> Settings:
    network = os.environ.get("XRPL_NETWORK", "devnet").lower()
    if network not in ("devnet", "local"):
        # Deliberate: this code must never be pointed at Mainnet or Testnet.
        raise RuntimeError("XRPL_NETWORK must be 'devnet' or 'local'")
    rpc = os.environ.get("XRPL_RPC_URL") or (LOCAL_RPC if network == "local" else DEVNET_RPC)
    return Settings(
        network=network,
        rpc_url=rpc,
        database_url=_database_url(),
        secrets_key=os.environ.get("SECRETS_KEY", ""),
        keystore_path=Path(os.environ.get("KEYSTORE_PATH", ROOT / ".secrets" / "keystore.json")),
        pool_mode=os.environ.get("POOL_MODE", "vault").lower(),
        batch_mode=os.environ.get("BATCH_MODE", "auto").lower(),
        batch_wave=int(os.environ.get("BATCH_WAVE") or 1),
        layers_parallel=(os.environ.get("LAYERS_PARALLEL") or "1") == "1",
        demo_mode=os.environ.get("DEMO_MODE", "0") == "1",
        explorer=os.environ.get("EXPLORER_URL", "https://devnet.xrpl.org"),
        registry_salt=os.environ.get("REGISTRY_SALT", ""),
        rules_path=Path(os.environ.get("RULES_PATH", ROOT / "rules.yaml")),
    )
