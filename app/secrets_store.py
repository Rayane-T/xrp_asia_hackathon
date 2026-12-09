"""Encryption at rest for wallet seeds and escrow preimages.

Everything secret is encrypted with a Fernet key taken from the SECRETS_KEY
environment variable. The key is never written to the repository or the database.
The keystore file lives under .secrets/ (git-ignored, mode 0600).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Optional

from cryptography.fernet import Fernet
from xrpl.wallet import Wallet

from app.config import get_settings


def generate_key() -> str:
    return Fernet.generate_key().decode()


def _fernet() -> Fernet:
    key = get_settings().secrets_key
    if not key:
        raise RuntimeError(
            "SECRETS_KEY is not set. Run `python -m scripts.init_env` to create a .env file."
        )
    return Fernet(key.encode())


def encrypt(plaintext: bytes) -> str:
    return _fernet().encrypt(plaintext).decode()


def decrypt(token: str) -> bytes:
    return _fernet().decrypt(token.encode())


class KeyStore:
    """Named XRPL wallets. Addresses are stored in clear, seeds encrypted."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path or get_settings().keystore_path)
        self._data: Dict[str, Dict[str, str]] = {}
        if self.path.exists():
            self._data = json.loads(self.path.read_text())

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(self._data, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    def names(self) -> list[str]:
        return sorted(k for k in self._data if not k.startswith("_"))

    def has(self, name: str) -> bool:
        return name in self._data

    def put(self, name: str, wallet: Wallet) -> None:
        self._data[name] = {"address": wallet.address, "seed": encrypt(wallet.seed.encode())}
        self._save()

    def require(self, *names: str) -> None:
        """Stop with a plain message when the accounts have not been created yet."""
        missing = [n for n in names if n not in self._data]
        if missing:
            raise SystemExit(
                f"No account named {missing[0]} yet: the setup has not run on this network.\n"
                "Run first:  python scripts/bootstrap.py")

    def address(self, name: str) -> str:
        return self._data[name]["address"]

    def wallet(self, name: str) -> Wallet:
        entry = self._data[name]
        return Wallet.from_seed(decrypt(entry["seed"]).decode())

    # Non-secret state shared by scripts (for example the vault id).
    def set_meta(self, key: str, value: str) -> None:
        self._data.setdefault("_meta", {})[key] = value
        self._save()

    def meta(self, key: str) -> Optional[str]:
        return self._data.get("_meta", {}).get(key)

    def name_of(self, address: str) -> Optional[str]:
        for name, entry in self._data.items():
            if not name.startswith("_") and entry["address"] == address:
                return name
        return None
