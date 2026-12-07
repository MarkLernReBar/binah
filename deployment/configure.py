"""Generate a private local Compose environment, leaving existing settings intact."""
import base64
import os
from pathlib import Path
import secrets

if __name__ == "__main__":
    target = Path(__file__).resolve().parents[1] / ".env"
    values = {key: secrets.token_urlsafe(48) for key in (
        "DJANGO_SECRET_KEY", "BINAH_DB_PASSWORD", "BINAH_MIGRATION_PASSWORD",
    )}
    values["BINAH_PROVIDER_SECRET_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as config:
        config.writelines(f"{key}={value}\n" for key, value in values.items())
    print(f"Created {target}")
