"""Configuración segura del botón de menú Telegram (MenuButtonWebApp / WebAppInfo) sin filtrar secretos."""

from __future__ import annotations

import asyncio
import importlib
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp

from config import normalize_webapp_url
from core.incident_reporter import redact_secrets

logger = logging.getLogger(__name__)

_MENU_MARKER_FILENAME = ".webapp_menu_active"
_DEFAULT_MENU_TEXT = "HydroCompress"


def _sanitize_error_text(raw: str, bot_token: str) -> str:
    txt = str(raw or "")
    tok = (bot_token or "").strip()
    if tok:
        txt = txt.replace(tok, "[REDACTED]")
    return redact_secrets(txt)[:240]


def _normalize_menu_text(raw: str) -> str:
    cleaned = " ".join(str(raw or "").split()).strip()
    if not cleaned:
        return _DEFAULT_MENU_TEXT
    return cleaned[:32]


def _validate_https_webapp_url(raw_url: str) -> str:
    norm = normalize_webapp_url(raw_url)
    if not norm:
        raise ValueError("WEBAPP_URL está vacío.")
    parsed = urlparse(norm)
    if parsed.query or parsed.fragment:
        raise ValueError("WEBAPP_URL no debe incluir query string (?...) ni fragmento (#...).")
    return norm


async def _try_hydrogram_menu_button(
    app: Any,
    *,
    enable: bool,
    menu_text: str,
    webapp_url: str,
    bot_token: str = "",
) -> bool:
    """Usa métodos/clases nativas de Hydrogram solo si realmente existen en la versión instalada."""
    setter = getattr(app, "set_chat_menu_button", None)
    if not callable(setter):
        return False

    try:
        htypes = importlib.import_module("hydrogram.types")
    except ImportError:
        return False

    try:
        if enable:
            menu_cls = getattr(htypes, "MenuButtonWebApp", None)
            info_cls = getattr(htypes, "WebAppInfo", None)
            if menu_cls is None or info_cls is None:
                return False
            button = menu_cls(text=menu_text, web_app=info_cls(url=webapp_url))
        else:
            cmd_cls = getattr(htypes, "MenuButtonCommands", None) or getattr(htypes, "MenuButtonDefault", None)
            if cmd_cls is None:
                return False
            button = cmd_cls()

        await setter(menu_button=button)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        safe = _sanitize_error_text(f"{type(exc).__name__}: {exc}", bot_token)
        logger.warning(
            "Setter nativo Hydrogram de botón de menú falló (%s); usando fallback Bot API: %s",
            "web_app" if enable else "commands",
            safe,
        )
        return False


async def _call_bot_api_set_menu_button(
    bot_token: str,
    payload: dict[str, Any],
    *,
    timeout_sec: float = 10.0,
) -> tuple[bool, str]:
    """Fallback oficial a la API HTTP de Telegram Bot (setChatMenuButton) con TLS estricto."""
    token = (bot_token or "").strip()
    if not token:
        return False, "BOT_TOKEN no configurado."

    url = f"https://api.telegram.org/bot{token}/setChatMenuButton"
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload, ssl=True) as resp:
                status = int(resp.status)
                try:
                    data = await resp.json(content_type=None)
                except Exception as json_exc:
                    return False, f"Respuesta no JSON de Telegram API (HTTP {status}): {_sanitize_error_text(str(json_exc), token)}"
                if status == 200 and isinstance(data, dict) and data.get("ok") is True:
                    return True, "ok"
                desc = data.get("description", f"HTTP {status}") if isinstance(data, dict) else f"HTTP {status}"
                return False, _sanitize_error_text(str(desc), token)
    except Exception as exc:
        return False, _sanitize_error_text(f"{type(exc).__name__}: {exc}", token)


async def sync_telegram_menu_button(app: Any, config: Any) -> tuple[bool, str]:
    """Sincroniza el botón de menú de la Mini App en Telegram según WEBAPP_ENABLED y WEBAPP_URL.

    - Si WEBAPP_ENABLED=1 y WEBAPP_URL es HTTPS válido: configura MenuButtonWebApp.
    - Si WEBAPP_ENABLED=0 y existía marcador previo de menú WebApp: restaura MenuButtonCommands.
    - Si WEBAPP_ENABLED=0 y no había marcador previo: no altera la configuración del bot.
    - Nunca lanza excepciones que impidan arrancar el bot tradicional ni expone BOT_TOKEN.
    """
    enabled = bool(getattr(config, "webapp_enabled", False))
    bot_token = str(getattr(config, "bot_token", "") or "").strip()
    data_dir = Path(getattr(config, "data_dir", Path(".")))
    marker_path = data_dir / _MENU_MARKER_FILENAME
    menu_text = _normalize_menu_text(str(getattr(config, "webapp_menu_button_text", _DEFAULT_MENU_TEXT) or ""))

    if not enabled:
        if not marker_path.is_file():
            return True, "disabled_unchanged"
        try:
            native_ok = await _try_hydrogram_menu_button(
                app,
                enable=False,
                menu_text=menu_text,
                webapp_url="",
                bot_token=bot_token,
            )
            if native_ok:
                marker_path.unlink(missing_ok=True)
                logger.info("Botón de menú de Telegram restaurado a comandos (Hydrogram nativo).")
                return True, "reset_hydrogram"

            api_ok, api_msg = await _call_bot_api_set_menu_button(
                bot_token,
                {"menu_button": {"type": "commands"}},
            )
            if api_ok:
                marker_path.unlink(missing_ok=True)
                logger.info("Botón de menú de Telegram restaurado a comandos (Bot API).")
                return True, "reset_bot_api"

            logger.warning("No se pudo restaurar el botón de menú al desactivar Mini App: %s", api_msg)
            return False, api_msg
        except Exception as exc:
            safe = _sanitize_error_text(str(exc), bot_token)
            logger.warning("Error restaurando botón de menú de Telegram: %s", safe)
            return False, safe

    raw_url = str(getattr(config, "webapp_url", "") or "").strip()
    try:
        webapp_url = _validate_https_webapp_url(raw_url)
    except ValueError as exc:
        msg = f"WEBAPP_URL inválida o no HTTPS; botón de menú WebApp omitido ({exc})."
        logger.warning("%s", msg)
        return False, msg

    try:
        native_ok = await _try_hydrogram_menu_button(
            app,
            enable=True,
            menu_text=menu_text,
            webapp_url=webapp_url,
            bot_token=bot_token,
        )
        if native_ok:
            data_dir.mkdir(parents=True, exist_ok=True)
            marker_path.write_text("active\n", encoding="utf-8")
            logger.info("Botón de menú WebApp configurado mediante Hydrogram nativo (%s -> %s).", menu_text, webapp_url)
            return True, "enabled_hydrogram"

        payload = {
            "menu_button": {
                "type": "web_app",
                "text": menu_text,
                "web_app": {"url": webapp_url},
            }
        }
        api_ok, api_msg = await _call_bot_api_set_menu_button(bot_token, payload)
        if api_ok:
            data_dir.mkdir(parents=True, exist_ok=True)
            marker_path.write_text("active\n", encoding="utf-8")
            logger.info("Botón de menú WebApp configurado mediante Telegram Bot API (%s -> %s).", menu_text, webapp_url)
            return True, "enabled_bot_api"

        logger.warning("No se pudo configurar el botón de menú WebApp en Telegram: %s", api_msg)
        return False, api_msg
    except Exception as exc:
        safe = _sanitize_error_text(str(exc), bot_token)
        logger.warning("Error configurando botón de menú WebApp en Telegram: %s", safe)
        return False, safe
