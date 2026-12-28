"""
ByteVault Cryptographic Module
Provides authenticated AES-256-GCM encryption and PBKDF2-HMAC-SHA256 key derivation
for protecting backup archives at rest.
"""

import hashlib
import os
from pathlib import Path
import struct
from typing import Optional

MAGIC = b"BYTV1"
SALT_SIZE = 16
NONCE_SIZE = 12
DEFAULT_ITERATIONS = 310_000
MAX_ITERATIONS = 10_000_000
HEADER_FMT = ">5sI16s12s"
HEADER_SIZE = struct.calcsize(HEADER_FMT)


class DecryptionError(Exception):
    """Raised when archive decryption or authentication fails."""


def _get_aesgcm():
    """Lazily import AESGCM so unencrypted workflows remain zero-dependency."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM
    except ImportError as exc:
        raise RuntimeError(
            "Authenticated encryption requires the 'cryptography' package. "
            "Install it with: pip install cryptography"
        ) from exc


def resolve_password(
    password: Optional[str] = None,
    password_env: Optional[str] = None,
    required: bool = False,
) -> Optional[str]:
    """Resolve encryption password from explicit argument or environment variables."""
    if password:
        return password
    if password_env:
        env_val = os.environ.get(password_env)
        if env_val:
            return env_val
    default_env = os.environ.get("BYTEVAULT_PASSWORD")
    if default_env:
        return default_env
    if required:
        raise ValueError(
            "Encryption password is required. Provide --password, --password-env, "
            "or set the BYTEVAULT_PASSWORD environment variable."
        )
    return None


def derive_key(password: str, salt: bytes, iterations: int = DEFAULT_ITERATIONS) -> bytes:
    """Derive a 256-bit AES key from a password and salt via PBKDF2-HMAC-SHA256."""
    if not password:
        raise ValueError("Password cannot be empty.")
    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
        dklen=32,
    )


def encrypt_bytes(
    plaintext: bytes,
    password: str,
    aad: bytes = b"",
    iterations: int = DEFAULT_ITERATIONS,
) -> bytes:
    """Encrypt raw bytes using PBKDF2-HMAC-SHA256 + AES-256-GCM."""
    aesgcm_cls = _get_aesgcm()
    salt = os.urandom(SALT_SIZE)
    nonce = os.urandom(NONCE_SIZE)
    key = derive_key(password, salt, iterations)
    ciphertext = aesgcm_cls(key).encrypt(nonce, plaintext, aad)
    header = struct.pack(HEADER_FMT, MAGIC, iterations, salt, nonce)
    return header + ciphertext


def decrypt_bytes(blob: bytes, password: str, aad: bytes = b"") -> bytes:
    """Decrypt and authenticate a ByteVault encrypted payload."""
    if len(blob) < HEADER_SIZE + 16:
        raise DecryptionError("Encrypted archive is truncated or malformed.")

    magic, iterations, salt, nonce = struct.unpack(HEADER_FMT, blob[:HEADER_SIZE])
    if magic != MAGIC:
        raise DecryptionError("Unrecognized encrypted archive header.")
    if iterations < 1 or iterations > MAX_ITERATIONS:
        raise DecryptionError("Invalid key derivation iteration count in header.")

    aesgcm_cls = _get_aesgcm()
    key = derive_key(password, salt, iterations)
    ciphertext = blob[HEADER_SIZE:]
    try:
        return aesgcm_cls(key).decrypt(nonce, ciphertext, aad)
    except Exception as exc:
        raise DecryptionError(
            "Decryption failed: invalid password, mismatched snapshot, or tampered archive."
        ) from exc


def encrypt_file(
    src_path: Path,
    dst_path: Path,
    password: str,
    aad: bytes = b"",
    iterations: int = DEFAULT_ITERATIONS,
) -> Path:
    """Encrypt a source file on disk and write the authenticated envelope to dst_path."""
    plaintext = Path(src_path).read_bytes()
    encrypted = encrypt_bytes(plaintext, password, aad=aad, iterations=iterations)
    out = Path(dst_path)
    out.write_bytes(encrypted)
    return out


def decrypt_to_bytes(src_path: Path, password: str, aad: bytes = b"") -> bytes:
    """Read and decrypt an encrypted archive file into memory."""
    blob = Path(src_path).read_bytes()
    return decrypt_bytes(blob, password, aad=aad)
