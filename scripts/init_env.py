"""Create .env with a fresh encryption key. Never overwrites an existing file."""
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cryptography.fernet import Fernet  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    env = ROOT / ".env"
    if env.exists():
        print(".env already exists, left untouched")
        return
    network = sys.argv[1] if len(sys.argv) > 1 else "devnet"
    template = (ROOT / ".env.example").read_text()
    text = template.replace("SECRETS_KEY=", "SECRETS_KEY=" + Fernet.generate_key().decode())
    text = text.replace("XRPL_NETWORK=devnet", f"XRPL_NETWORK={network}")
    for name in ("POSTGRES_PASSWORD", "APP_DB_PASSWORD", "REGISTRY_SALT"):
        text = text.replace(f"\n{name}=\n", f"\n{name}={secrets.token_hex(24)}\n")
    fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    print(f"wrote .env for {network} (mode 0600, git-ignored)")


if __name__ == "__main__":
    main()
