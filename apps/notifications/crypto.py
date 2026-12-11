import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _get_fernet_key() -> bytes:
    """
    Derive a valid 32-byte urlsafe base64 Fernet key from settings.SETTINGS_ENCRYPTION_KEY
    if configured, otherwise derive deterministically from settings.SECRET_KEY.
    """
    raw_env_key = (getattr(settings, "SETTINGS_ENCRYPTION_KEY", "") or "").strip()
    if raw_env_key:
        candidate = raw_env_key.encode("utf-8")
        try:
            Fernet(candidate)
            return candidate
        except (ValueError, TypeError):
            return base64.urlsafe_b64encode(hashlib.sha256(candidate).digest())

    digest = hashlib.sha256(f"fleet2-smtp:{settings.SECRET_KEY}".encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _get_fernet() -> Fernet:
    return Fernet(_get_fernet_key())


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a plaintext secret string using Fernet symmetric encryption."""
    if not plaintext:
        return ""
    token = _get_fernet().encrypt(plaintext.encode("utf-8"))
    return token.decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt a Fernet-encrypted secret string back to plaintext."""
    if not ciphertext:
        return ""
    try:
        plaintext = _get_fernet().decrypt(ciphertext.encode("ascii"))
    except (InvalidToken, ValueError) as exc:
        raise ValueError("Unable to decrypt stored secret with current encryption key.") from exc
    return plaintext.decode("utf-8")
