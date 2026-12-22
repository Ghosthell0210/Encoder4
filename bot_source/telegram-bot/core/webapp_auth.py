"""Autenticación oficial HMAC-SHA256 de Telegram initData y resolución de roles para la Mini App."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qsl

logger = logging.getLogger(__name__)

WebAppRole = Literal["owner", "authorized", "denied"]

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAX_INITDATA_BYTES = 16 * 1024
_CLOCK_SKEW_SEC = 60

OWNER_PERMISSIONS: tuple[str, ...] = (
    "overview:read",
    "operations:read",
    "operations:cancel_own",
    "operations:cancel_all",
    "history:read",
    "fs:read",
    "fs:write",
    "links:manage",
    "media:tools",
    "events:read",
    "admin:logs:read",
    "admin:incidents:read",
    "admin:audit:read",
    "admin:settings:read",
    "admin:settings:write",
    "admin:users:read",
    "admin:users:write",
    "admin:backups:write",
    "admin:system:write",
)

AUTHORIZED_PERMISSIONS: tuple[str, ...] = (
    "overview:read",
    "operations:read",
    "operations:cancel_own",
    "history:read",
    "fs:read",
    "fs:write",
    "links:manage",
    "media:tools",
    "events:read",
)


class WebAppAuthError(ValueError):
    """Error de validación de initData de Telegram con código estable para HTTP."""

    def __init__(self, code: str, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True, slots=True)
class WebAppIdentity:
    """Identidad validada por HMAC-SHA256 sin almacenar initData ni secretos."""

    user_id: int
    username: str
    first_name: str
    last_name: str
    language_code: str
    is_premium: bool
    auth_date: int
    role: WebAppRole
    permissions: tuple[str, ...]

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "language_code": self.language_code,
            "is_premium": self.is_premium,
            "auth_date": self.auth_date,
            "role": self.role,
            "permissions": list(self.permissions),
        }


def extract_init_data_from_headers(headers: Any) -> str:
    """Extrae initData únicamente desde cabeceras HTTP (nunca desde query string)."""
    raw = str(headers.get("X-Telegram-Init-Data") or "").strip()
    if raw:
        return raw
    auth_hdr = str(headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("tma "):
        return auth_hdr[4:].strip()
    return ""


def verify_telegram_init_data(
    raw_init_data: str,
    bot_token: str,
    *,
    max_age_sec: int = 3600,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Verifica firma HMAC-SHA256 oficial de Telegram WebApp initData y antigüedad auth_date.

    Procedimiento oficial de Telegram:
    1) Parsear query string en pares (key, value) sin duplicados.
    2) Construir data_check_string ordenando alfabéticamente todos los campos excepto 'hash'.
    3) secret_key = HMAC-SHA256(key=b"WebAppData", msg=bot_token).
    4) expected_hash = HMAC-SHA256(key=secret_key, msg=data_check_string).hexdigest().
    5) Comparar en tiempo constante contra 'hash'.
    6) Validar 'auth_date' contra ventana de expiración (evita replay).
    """
    token = (bot_token or "").strip()
    if not token:
        raise WebAppAuthError("bot_token_unconfigured", "Autenticación Telegram no disponible.", status=503)

    raw = (raw_init_data or "").strip()
    if not raw:
        raise WebAppAuthError("missing_init_data", "Falta cabecera X-Telegram-Init-Data.", status=401)
    if len(raw.encode("utf-8", errors="ignore")) > _MAX_INITDATA_BYTES:
        raise WebAppAuthError("init_data_too_large", "initData excede el tamaño máximo permitido.", status=400)

    pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=False)
    if not pairs:
        raise WebAppAuthError("invalid_init_data", "Formato initData inválido.", status=401)

    seen_keys: set[str] = set()
    data_fields: dict[str, str] = {}
    for key, val in pairs:
        if not key or key in seen_keys:
            raise WebAppAuthError("duplicate_or_empty_field", "initData contiene campos duplicados o vacíos.", status=401)
        seen_keys.add(key)
        data_fields[key] = val

    provided_hash = data_fields.pop("hash", "").strip()
    if not provided_hash or not _HEX_64_RE.fullmatch(provided_hash):
        raise WebAppAuthError("invalid_hash", "Firma initData ausente o con formato inválido.", status=401)

    data_check_string = "\n".join(f"{k}={data_fields[k]}" for k in sorted(data_fields.keys()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(provided_hash.lower(), expected_hash.lower()):
        raise WebAppAuthError("invalid_signature", "Firma criptográfica de Telegram inválida.", status=401)

    raw_auth_date = data_fields.get("auth_date", "").strip()
    if not raw_auth_date or not raw_auth_date.isdigit():
        raise WebAppAuthError("invalid_auth_date", "Campo auth_date ausente o inválido.", status=401)
    auth_date = int(raw_auth_date)
    current_ts = int(time.time()) if now_ts is None else int(now_ts)
    if auth_date <= 0:
        raise WebAppAuthError("invalid_auth_date", "Campo auth_date inválido.", status=401)
    if auth_date > current_ts + _CLOCK_SKEW_SEC:
        raise WebAppAuthError("auth_date_in_future", "Campo auth_date está en el futuro.", status=401)

    effective_max_age = max(60, min(86400, int(max_age_sec or 3600)))
    if current_ts - auth_date > effective_max_age:
        raise WebAppAuthError("init_data_expired", "La sesión de Telegram expiró. Reabre la Mini App.", status=401)

    raw_user = data_fields.get("user", "").strip()
    if not raw_user:
        raise WebAppAuthError("missing_user", "initData no contiene información de usuario.", status=401)
    try:
        user_obj = json.loads(raw_user)
    except json.JSONDecodeError as exc:
        logger.warning("initData firmado con JSON de usuario inválido: %s", exc)
        raise WebAppAuthError("invalid_user_json", "Datos de usuario inválidos en initData.", status=401) from exc

    if not isinstance(user_obj, dict):
        raise WebAppAuthError("invalid_user_json", "Datos de usuario inválidos en initData.", status=401)

    raw_uid = user_obj.get("id")
    if isinstance(raw_uid, bool) or not isinstance(raw_uid, int) or raw_uid <= 0:
        raise WebAppAuthError("invalid_user_id", "Identificador de usuario inválido en initData.", status=401)

    return {
        "user": user_obj,
        "auth_date": auth_date,
    }


async def resolve_webapp_role(user_id: int, owner_id: int, db: Any | None) -> WebAppRole:
    """Determina el rol usando exclusivamente config.owner_id y la lista blanca en SQLite."""
    if user_id <= 0:
        return "denied"
    if owner_id > 0 and user_id == owner_id:
        return "owner"
    if db is None:
        return "denied"
    try:
        record = await db.get_user(user_id)
    except Exception as exc:
        logger.warning("Error consultando permisos de usuario %s para Mini App: %s", user_id, exc)
        return "denied"
    return "authorized" if record is not None else "denied"


async def authenticate_webapp_init_data(
    raw_init_data: str,
    *,
    bot_token: str,
    owner_id: int,
    db: Any | None,
    max_age_sec: int = 3600,
    now_ts: int | None = None,
) -> WebAppIdentity:
    """Valida initData oficial y devuelve la identidad con su rol y permisos resueltos."""
    verified = verify_telegram_init_data(
        raw_init_data,
        bot_token,
        max_age_sec=max_age_sec,
        now_ts=now_ts,
    )
    user_obj = verified["user"]
    user_id = int(user_obj["id"])
    role = await resolve_webapp_role(user_id, int(owner_id or 0), db)
    if role == "owner":
        perms = OWNER_PERMISSIONS
    elif role == "authorized":
        perms = AUTHORIZED_PERMISSIONS
    else:
        perms = ()
    return WebAppIdentity(
        user_id=user_id,
        username=str(user_obj.get("username") or "").strip()[:64],
        first_name=str(user_obj.get("first_name") or "").strip()[:64],
        last_name=str(user_obj.get("last_name") or "").strip()[:64],
        language_code=str(user_obj.get("language_code") or "").strip()[:16],
        is_premium=bool(user_obj.get("is_premium", False)),
        auth_date=int(verified["auth_date"]),
        role=role,
        permissions=perms,
    )
