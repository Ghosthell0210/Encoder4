"""Helpers fail-closed para autorizar callbacks ligados a recursos temporales."""

from __future__ import annotations

from typing import Any


def callback_owner_matches(requester_id: Any, resource_owner_id: Any, bot_owner_id: Any) -> bool:
    """True solo si los IDs son enteros positivos (no bool) y el solicitante es dueño o admin."""
    if (
        isinstance(requester_id, bool)
        or isinstance(resource_owner_id, bool)
        or isinstance(bot_owner_id, bool)
    ):
        return False
    try:
        requester = int(requester_id)
        resource_owner = int(resource_owner_id)
        bot_owner = int(bot_owner_id)
    except (TypeError, ValueError, OverflowError):
        return False
    if requester <= 0 or resource_owner <= 0 or bot_owner <= 0:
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
