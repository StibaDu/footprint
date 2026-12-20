from __future__ import annotations

import json
import os
import subprocess
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from .config import data_dir

KEYCHAIN_SERVICE = "com.footprint.vault"
KEYCHAIN_ACCOUNT = "default"
PREFIX = "enc:v1:"


def _keychain_get() -> str | None:
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return None


def _keychain_add(key: str) -> bool:
    try:
        result = subprocess.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-a",
                KEYCHAIN_ACCOUNT,
                "-s",
                KEYCHAIN_SERVICE,
                "-w",
                key,
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _file_key() -> bytes:
    path = data_dir() / "vault.key"
    if path.exists():
        return path.read_bytes().strip()
    key = Fernet.generate_key()
    path.write_bytes(key)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return key


def _load_key() -> bytes:
    env_key = os.environ.get("FOOTPRINT_VAULT_KEY", "").strip()
    if env_key:
        return env_key.encode()
    key = _keychain_get()
    if key:
        return key.encode()
    generated = Fernet.generate_key()
    if _keychain_add(generated.decode()):
        return generated
    return _file_key()


def fernet() -> Fernet:
    return Fernet(_load_key())


def encrypt_text(value: str | None) -> str | None:
    if value is None:
        return None
    token = fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return PREFIX + token


def decrypt_text(value: str | None) -> str:
    if value is None:
        return ""
    if not value.startswith(PREFIX):
        return value
    token = value[len(PREFIX) :]
    try:
        return fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError(
            "Could not decrypt local vault data. The vault key changed or the database was copied "
            "from another Mac. Restore the original Keychain item 'com.footprint.vault' or backup."
        ) from exc


def encrypt_json(value: Any) -> str:
    return encrypt_text(json.dumps(value, ensure_ascii=False)) or ""


def decrypt_json(value: str | None, default: Any = None) -> Any:
    if not value:
        return {} if default is None else default
    text = decrypt_text(value)
    if not text:
        return {} if default is None else default
    return json.loads(text)
