"""Manejadores de Telegram para tasas de cambio de elTOQUE (/tasas, /eltoque y /settasas)."""

from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from hydrogram import Client, filters
from hydrogram.enums import ParseMode
from hydrogram.errors import MessageNotModified
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.eltoque_rates import (
    ELTOQUE_DOCS_URL,
    ELTOQUE_TOKEN_URL,
    ElToqueApiError,
    ElToqueRatesClient,
    format_formal_message,
    format_history_message,
    format_informal_message,
    mask_token_preview,
    normalize_currency_code,
    parse_conversion_query,
    sanitize_eltoque_error,
)

logger = logging.getLogger("hydrocompress.rates_handlers")

_VIEW_TTL_SEC = 3600.0
_MAX_RATE_VIEWS = 120
_HISTORY_CURRENCIES = ("USD", "EUR", "CAD", "USDT_TRC20")


def _build_rates_keyboard(
    view_id: str,
    *,
    active_tab: str,
    hist_currency: str = "USD",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                "• Informales •" if active_tab == "informal" else "💵 Informales",
                callback_data=f"eltoq:{view_id}:tab:informal",
            ),
            InlineKeyboardButton(
                "• Bancos/BCC •" if active_tab == "formal" else "🏦 Bancos/BCC",
                callback_data=f"eltoq:{view_id}:tab:formal",
            ),
            InlineKeyboardButton(
                "• Histórico •" if active_tab == "history" else "📈 Histórico",
                callback_data=f"eltoq:{view_id}:tab:history",
            ),
        ]
    ]
    if active_tab == "history":
        hist_row: list[InlineKeyboardButton] = []
        for code in _HISTORY_CURRENCIES:
            short_lbl = "USDT" if code == "USDT_TRC20" else code
            lbl = f"· {short_lbl} ·" if hist_currency == code else short_lbl
            hist_row.append(InlineKeyboardButton(lbl, callback_data=f"eltoq:{view_id}:cur:{code}"))
        rows.append(hist_row)
    rows.append(
        [
            InlineKeyboardButton("🔄 Actualizar", callback_data=f"eltoq:{view_id}:refresh"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def register_rates_handlers(
    app: Client,
    config: Any | None = None,
    db: Any | None = None,
    rates_client: ElToqueRatesClient | None = None,
) -> None:
    """Registra /tasas (/eltoque) y el comando de dueño /settasas."""
    client_api = rates_client or ElToqueRatesClient()
    pending_views: dict[str, dict[str, Any]] = {}

    def _cleanup_views() -> None:
        now = time.time()
        for key, item in list(pending_views.items()):
            if now - float(item.get("ts") or 0.0) > _VIEW_TTL_SEC:
                pending_views.pop(key, None)
        if len(pending_views) > _MAX_RATE_VIEWS:
            oldest = sorted(pending_views.items(), key=lambda kv: float(kv[1].get("ts") or 0.0))
            for key, _ in oldest[: len(pending_views) - _MAX_RATE_VIEWS]:
                pending_views.pop(key, None)

    async def _is_authorized(msg_or_cb: Message | CallbackQuery) -> bool:
        user = getattr(msg_or_cb, "from_user", None)
        if not user:
            return False
        if db is not None and config is not None:
            return bool(await db.is_authorized(user.id, config.owner_id))
        return True

    def _is_owner(user_id: int) -> bool:
        owner_id = int(getattr(config, "owner_id", 0) or 0) if config is not None else 0
        return owner_id > 0 and int(user_id) == owner_id

    async def _resolve_token() -> str:
        tok = str(getattr(config, "eltoque_api_token", "") or "").strip() if config is not None else ""
        if tok:
            return tok
        if db is not None and hasattr(db, "get_setting"):
            try:
                saved = str(await db.get_setting("eltoque_api_token", "") or "").strip()
                if saved and config is not None:
                    config.eltoque_api_token = saved
                return saved
            except Exception as exc:
                logger.warning("No se pudo leer eltoque_api_token desde SQLite: %s", exc)
        return ""

    async def _render_view(
        *,
        token: str,
        tab: str,
        hist_currency: str,
        conversion: tuple[float, str] | None,
        force_refresh: bool,
    ) -> str:
        if tab == "formal":
            payload, from_cache = await client_api.fetch_formal_rates(token, force_refresh=force_refresh)
            return format_formal_message(payload, from_cache=from_cache)
        if tab == "history":
            payload, from_cache = await client_api.fetch_history(
                token,
                moneda=hist_currency,
                days=7,
                force_refresh=force_refresh,
            )
            return format_history_message(payload, moneda=hist_currency, days=7, from_cache=from_cache)
        payload, from_cache = await client_api.fetch_informal_rates(token, force_refresh=force_refresh)
        return format_informal_message(payload, from_cache=from_cache, conversion=conversion)

    @app.on_message(filters.command(["tasas", "eltoque"]))
    async def cmd_tasas(_client: Client, message: Message) -> None:
        if not await _is_authorized(message):
            return
        user = getattr(message, "from_user", None)
        uid = int(getattr(user, "id", 0) or 0)

        token = await _resolve_token()
        if not token:
            setup_hint = (
                "Usa <code>/settasas TU_TOKEN</code> (tu mensaje se borrará automáticamente) "
                "o configura <code>ELTOQUE_API_TOKEN</code> en <code>.env</code>."
                if _is_owner(uid)
                else "Pide al administrador del bot que configure <code>ELTOQUE_API_TOKEN</code>."
            )
            await message.reply_text(
                "🔑 <b>HYDROCOMPRESS · CONFIGURACIÓN DE ELTOQUE</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "🟡 <b>ESTADO</b>\n"
                "No hay una clave API configurada.\n\n"
                "🧭 <b>CONFIGURACIÓN</b>\n"
                f"├ Solicitud gratuita: {ELTOQUE_TOKEN_URL}\n"
                f"├ Documentación: {ELTOQUE_DOCS_URL}\n"
                f"└ {setup_hint}",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return

        parts = (getattr(message, "text", None) or "").split(maxsplit=1)
        raw_arg = parts[1].strip() if len(parts) > 1 else ""
        low_arg = raw_arg.lower()

        tab = "informal"
        hist_currency = "USD"
        conversion: tuple[float, str] | None = None

        if low_arg in {"bancos", "banco", "formal", "formales", "bcc", "cadeca"}:
            tab = "formal"
        elif low_arg.startswith(("hist", "historico", "histórico")):
            tab = "history"
            sub = low_arg.split(maxsplit=1)
            if len(sub) > 1:
                parsed_cur = normalize_currency_code(sub[1])
                if parsed_cur:
                    hist_currency = parsed_cur
        elif raw_arg:
            conversion = parse_conversion_query(raw_arg)
            if conversion is None and len(raw_arg) <= 15 and raw_arg.replace("_", "").isalnum():
                tab = "history"
                hist_currency = normalize_currency_code(raw_arg) or "USD"

        wait_msg = await message.reply_text("⏳ Consultando tasas en elTOQUE v2...")
        try:
            text_out = await _render_view(
                token=token,
                tab=tab,
                hist_currency=hist_currency,
                conversion=conversion,
                force_refresh=False,
            )
        except ElToqueApiError as api_exc:
            await wait_msg.edit_text(
                f"❌ <b>No se pudieron consultar las tasas de elTOQUE</b>\n{api_exc}",
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as exc:
            safe_err = sanitize_eltoque_error(str(exc), token)
            logger.warning("Error inesperado en /tasas: %s", safe_err)
            await wait_msg.edit_text("❌ Error interno consultando las tasas de elTOQUE.")
            return

        _cleanup_views()
        view_id = f"r_{secrets.token_hex(4)}"
        pending_views[view_id] = {
            "ts": time.time(),
            "user_id": uid,
            "tab": tab,
            "hist_currency": hist_currency,
            "conversion": conversion,
        }
        await wait_msg.edit_text(
            text_out,
            reply_markup=_build_rates_keyboard(view_id, active_tab=tab, hist_currency=hist_currency),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    @app.on_callback_query(filters.regex(r"^eltoq:"))
    async def cb_tasas(_client: Client, callback: CallbackQuery) -> None:
        if not await _is_authorized(callback):
            await callback.answer("Sin permiso.", show_alert=True)
            return
        user = getattr(callback, "from_user", None)
        uid = int(getattr(user, "id", 0) or 0)
        parts = str(getattr(callback, "data", "") or "").split(":")
        if len(parts) < 3:
            await callback.answer("Acción inválida.")
            return

        view_id = parts[1]
        action = parts[2]
        _cleanup_views()
        state = pending_views.get(view_id)
        if state is None:
            state = {"ts": time.time(), "user_id": uid, "tab": "informal", "hist_currency": "USD", "conversion": None}
            pending_views[view_id] = state
        elif int(state.get("user_id") or 0) not in {0, uid} and not _is_owner(uid):
            await callback.answer("Abre tu propia consulta con /tasas.", show_alert=True)
            return

        force_refresh = False
        if action == "tab" and len(parts) >= 4:
            tab = parts[3] if parts[3] in {"informal", "formal", "history"} else "informal"
            state["tab"] = tab
        elif action == "cur" and len(parts) >= 4:
            state["tab"] = "history"
            state["hist_currency"] = normalize_currency_code(parts[3]) or "USD"
        elif action == "refresh":
            force_refresh = True
        else:
            await callback.answer("Acción desconocida.")
            return

        state["ts"] = time.time()
        token = await _resolve_token()
        if not token:
            await callback.answer("Falta ELTOQUE_API_TOKEN.", show_alert=True)
            return

        try:
            text_out = await _render_view(
                token=token,
                tab=str(state.get("tab") or "informal"),
                hist_currency=str(state.get("hist_currency") or "USD"),
                conversion=state.get("conversion"),
                force_refresh=force_refresh,
            )
        except ElToqueApiError as api_exc:
            await callback.answer(str(api_exc)[:180], show_alert=True)
            return
        except Exception as exc:
            logger.warning("Error actualizando vista /tasas: %s", sanitize_eltoque_error(str(exc), token))
            await callback.answer("Error consultando elTOQUE.", show_alert=True)
            return

        kb = _build_rates_keyboard(
            view_id,
            active_tab=str(state.get("tab") or "informal"),
            hist_currency=str(state.get("hist_currency") or "USD"),
        )
        try:
            await callback.message.edit_text(
                text_out,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except MessageNotModified:
            logger.debug("Vista /tasas sin cambios al refrescar (%s).", view_id)
        await callback.answer("Actualizado" if force_refresh else "")

    @app.on_message(filters.command(["settasas"]))
    async def cmd_settasas(_client: Client, message: Message) -> None:
        user = getattr(message, "from_user", None)
        uid = int(getattr(user, "id", 0) or 0)
        if not _is_owner(uid):
            return

        raw_text = str(getattr(message, "text", None) or "").strip()
        parts = raw_text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""

        if arg and hasattr(message, "delete"):
            try:
                await message.delete()
            except Exception as del_exc:
                logger.debug("No se pudo borrar mensaje con token en /settasas: %s", del_exc)

        if not arg:
            current = await _resolve_token()
            status_txt = (
                f"Configurado (<code>{mask_token_preview(current)}</code>)"
                if current
                else "No configurado"
            )
            await message.reply_text(
                "⚙️ <b>HYDROCOMPRESS · AJUSTES DE ELTOQUE</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "🔐 <b>CLAVE API</b>\n"
                f"└ Estado: {status_txt}\n\n"
                "🧭 <b>ACCIONES</b>\n"
                "├ Guardar: <code>/settasas TU_CLAVE_API</code> (mensaje eliminado automáticamente)\n"
                "├ Borrar: <code>/settasas clear</code>\n"
                f"└ Registro gratuito: {ELTOQUE_TOKEN_URL}",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return

        if arg.lower() in {"clear", "off", "none", "borrar", "eliminar"}:
            if db is not None and hasattr(db, "set_setting"):
                await db.set_setting("eltoque_api_token", "")
            if config is not None:
                config.eltoque_api_token = ""
            client_api.clear_cache()
            await message.reply_text(
                "⚙️ <b>HYDROCOMPRESS · AJUSTES DE ELTOQUE</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "🟢 <b>CLAVE API ELIMINADA</b>\n"
                "La configuración se limpió y la caché fue reiniciada.",
                parse_mode=ParseMode.HTML,
            )
            return

        if any(ch.isspace() for ch in arg) or len(arg) < 16:
            await message.reply_text(
                "⚙️ <b>HYDROCOMPRESS · AJUSTES DE ELTOQUE</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "🔴 <b>FORMATO NO VÁLIDO</b>\n"
                "Pega exactamente la Clave API de elTOQUE, sin espacios.",
                parse_mode=ParseMode.HTML
            )
            return

        if db is not None and hasattr(db, "set_setting"):
            await db.set_setting("eltoque_api_token", arg)
        if config is not None:
            config.eltoque_api_token = arg
        client_api.clear_cache()
        await message.reply_text(
            "⚙️ <b>HYDROCOMPRESS · AJUSTES DE ELTOQUE</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🟢 <b>CLAVE API GUARDADA</b>\n"
            f"├ Vista protegida: <code>{mask_token_preview(arg)}</code>\n"
            "└ Ya puedes usar <code>/tasas</code>.",
            parse_mode=ParseMode.HTML,
        )
