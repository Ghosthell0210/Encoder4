"""Helpers fail-closed para autorizar callbacks ligados a recursos temporales."""

from __future__ import annotations

from typing import Any


def parse_positive_owner_id(value: Any) -> int | None:
    """Devuelve value solo si es un int positivo real (excluye bool, float y str)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def callback_owner_matches(requester_id: Any, resource_owner_id: Any, bot_owner_id: Any) -> bool:
    """True solo si los tres IDs son int positivos reales y el solicitante es dueño o admin."""
    requester = parse_positive_owner_id(requester_id)
    resource_owner = parse_positive_owner_id(resource_owner_id)
    bot_owner = parse_positive_owner_id(bot_owner_id)
    if requester is None or resource_owner is None or bot_owner is None:
        return False
    return requester == resource_owner or requester == bot_owner


async def authorize_callback_owner(
    query: Any,
    *,
    resource_owner_id: Any,
    bot_owner_id: Any,
    resource_exists: bool = True,
    expired_message: str = "La solicitud expiró o ya no existe.",
    unauthorized_message: str = "No autorizado.",
) -> bool:
    """Responde y deniega si el recurso no existe o su propietario no es verificable."""
    if not resource_exists:
        await query.answer(expired_message, show_alert=True)
        return False
    requester = getattr(getattr(query, "from_user", None), "id", None)
    if not callback_owner_matches(requester, resource_owner_id, bot_owner_id):
        await query.answer(unauthorized_message, show_alert=True)
        return False
    return True
