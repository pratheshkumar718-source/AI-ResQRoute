"""Security utilities: HMAC-signed expiring tokens, secret management, and bcrypt password hashing."""
import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Optional

import bcrypt

from .db import DATA

logger = logging.getLogger("resqroute.security")

TOKEN_TTL_SECONDS = 30 * 24 * 60 * 60  # 30 days
ALLOWED_REGISTRATION_ROLES = {"citizen", "driver", "hospital", "police"}
_INSECURE_DEFAULTS = {
    "",
    "change-me-long-random-string",
    "resqroute-secure-token-secret-2026",
}


def is_production() -> bool:
    env = (os.getenv("RESQ_ENV") or os.getenv("ENVIRONMENT") or "").strip().lower()
    if env in ("prod", "production"):
        return True
    if (os.getenv("RENDER") or "").strip().lower() in ("1", "true", "yes"):
        return True
    return False


def get_secret_salt() -> str:
    """Resolve HMAC signing secret.

    - In production: RESQ_SECRET_SALT env var is required and cannot be a placeholder.
    - In local development: uses RESQ_SECRET_SALT if provided, otherwise generates and
      persists a random secret in an ignored local file under DATA/.resq_secret.
    """
    env_secret = os.getenv("RESQ_SECRET_SALT", "").strip()
    if is_production():
        if env_secret in _INSECURE_DEFAULTS or len(env_secret) < 16:
            raise RuntimeError(
                "RESQ_SECRET_SALT must be set to a strong secret (>=16 chars) in production."
            )
        return env_secret

    if env_secret and env_secret not in _INSECURE_DEFAULTS:
        return env_secret

    data_dir = Path(os.getenv("RESQ_DATA_DIR", str(DATA)))
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_file = data_dir / ".resq_secret"
    if secret_file.is_file():
        existing = secret_file.read_text(encoding="utf-8").strip()
        if len(existing) >= 16:
            return existing

    generated = secrets.token_urlsafe(48)
    secret_file.write_text(generated, encoding="utf-8")
    try:
        os.chmod(secret_file, 0o600)
    except OSError:
        pass
    logger.info("Generated local development signing secret at %s", secret_file)
    return generated


def create_token(user_id: int, now_ts: Optional[int] = None) -> str:
    """Create an HMAC-SHA256 signed token containing user_id, issued_at, and 30-day expiry."""
    iat = int(now_ts if now_ts is not None else time.time())
    exp = iat + TOKEN_TTL_SECONDS
    raw_payload = f"{int(user_id)}:{iat}:{exp}".encode("ascii")
    payload_b64 = base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")
    secret = get_secret_salt().encode("utf-8")
    sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"v1.{payload_b64}.{sig}"


def parse_token(tok: Optional[str], now_ts: Optional[int] = None) -> Optional[int]:
    """Verify HMAC signature (constant-time) and expiry of a token; return user_id or None."""
    if not tok or not isinstance(tok, str):
        return None
    clean = tok.strip()
    if clean.lower().startswith("bearer "):
        clean = clean[7:].strip()
    parts = clean.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return None

    _, payload_b64, sig = parts
    if not payload_b64 or not sig:
        return None

    try:
        secret = get_secret_salt().encode("utf-8")
    except RuntimeError as exc:
        logger.error("Token verification aborted due to missing production secret: %s", exc)
        return None

    expected_sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None

    try:
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
        uid_s, iat_s, exp_s = decoded.split(":")
        uid = int(uid_s)
        iat = int(iat_s)
        exp = int(exp_s)
    except Exception:
        return None

    current_ts = int(now_ts if now_ts is not None else time.time())
    if uid <= 0 or exp <= current_ts or iat > current_ts + 60:
        return None
    return uid


def legacy_sha256_hash(password: str) -> str:
    return hashlib.sha256(("resq-demo-salt:" + password).encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, stored_hash: str) -> tuple[bool, bool]:
    """Verify password against bcrypt or legacy SHA-256 hash.

    Returns (is_valid, needs_upgrade_to_bcrypt).
    """
    if not stored_hash:
        return False, False
    if stored_hash.startswith(("$2a$", "$2b$", "$2y$")):
        try:
            ok = bcrypt.checkpw(password.encode("utf-8"), stored_hash.encode("utf-8"))
            return ok, False
        except Exception as exc:
            logger.warning("bcrypt verification error: %s", exc)
            return False, False

    ok = hmac.compare_digest(legacy_sha256_hash(password), stored_hash)
    return ok, ok
