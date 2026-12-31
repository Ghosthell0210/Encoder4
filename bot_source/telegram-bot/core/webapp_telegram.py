"""Configuración segura del botón de menú Telegram (MenuButtonWebApp / WebAppInfo) sin filtrar secretos."""

from __future__ import annotations

import asyncio
import importlib
import json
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


def _sanitize_menu_api_result(data: Any, bot_token: str) -> str:
    if isinstance(data, dict):
        summary: dict[str, Any] = {}
        for key in ("ok", "error_code", "description", "result"):
            if key in data:
                summary[key] = data[key]
        raw = json.dumps(summary or data, ensure_ascii=False, sort_keys=True)
    else:
        raw = repr(data)
    return _sanitize_error_text(raw, bot_token)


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

        res = await setter(menu_button=button)
        logger.info(
            "Hydrogram set_chat_menu_button (%s) respondió: %s",
            "web_app" if enable else "commands",
            _sanitize_menu_api_result(res, bot_token),
        )
        if res is False:
            return False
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
    client_session_cls = getattr(aiohttp, "ClientSession", None)
    client_timeout_cls = getattr(aiohttp, "ClientTimeout", None)
    if client_session_cls is None or client_timeout_cls is None:
        return False, "aiohttp no disponible."

    scope = f"chat_id={int(payload['chat_id'])}" if payload.get("chat_id") else "predeterminado"
    btn_type = str((payload.get("menu_button") or {}).get("type") or "desconocido")
    url = f"https://api.telegram.org/bot{token}/setChatMenuButton"
    timeout = client_timeout_cls(total=timeout_sec)
    try:
        async with client_session_cls(timeout=timeout) as session:
            async with session.post(url, json=payload, ssl=True) as resp:
                status = int(resp.status)
                try:
                    data = await resp.json(content_type=None)
                except Exception as json_exc:
                    err_msg = f"Respuesta no JSON de Telegram API (HTTP {status}): {_sanitize_error_text(str(json_exc), token)}"
                    logger.warning("Bot API setChatMenuButton (%s, %s) -> %s", scope, btn_type, err_msg)
                    return False, err_msg
                safe_json = _sanitize_menu_api_result(data, token)
                if status == 200 and isinstance(data, dict) and data.get("ok") is True:
                    logger.info("Bot API setChatMenuButton (%s, %s) -> HTTP %d %s", scope, btn_type, status, safe_json)
                    return True, "ok"
                logger.warning("Bot API setChatMenuButton (%s, %s) -> HTTP %d %s", scope, btn_type, status, safe_json)
                desc = data.get("description", f"HTTP {status}") if isinstance(data, dict) else f"HTTP {status}"
                return False, _sanitize_error_text(str(desc), token)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        err_msg = _sanitize_error_text(f"{type(exc).__name__}: {exc}", token)
        logger.warning("Error de transporte en Bot API setChatMenuButton (%s, %s): %s", scope, btn_type, err_msg)
        return False, err_msg


async def _call_bot_api_get_menu_button(
    bot_token: str,
    *,
    chat_id: int | None = None,
    timeout_sec: float = 10.0,
) -> tuple[bool | None, dict[str, Any] | str]:
    """Consulta oficial a getChatMenuButton en Telegram Bot API (predeterminado o por chat_id) con TLS estricto."""
    token = (bot_token or "").strip()
    if not token:
        return False, "BOT_TOKEN no configurado."
    client_session_cls = getattr(aiohttp, "ClientSession", None)
    client_timeout_cls = getattr(aiohttp, "ClientTimeout", None)
    if client_session_cls is None or client_timeout_cls is None:
        return None, "aiohttp_no_disponible"

    scope = f"chat_id={int(chat_id)}" if chat_id is not None and int(chat_id) != 0 else "predeterminado"
    url = f"https://api.telegram.org/bot{token}/getChatMenuButton"
    body: dict[str, Any] = {"chat_id": int(chat_id)} if chat_id is not None and int(chat_id) != 0 else {}
    timeout = client_timeout_cls(total=timeout_sec)
    try:
        async with client_session_cls(timeout=timeout) as session:
            async with session.post(url, json=body, ssl=True) as resp:
                status = int(resp.status)
                try:
                    data = await resp.json(content_type=None)
                except Exception as json_exc:
                    err_msg = f"Respuesta no JSON en getChatMenuButton (HTTP {status}): {_sanitize_error_text(str(json_exc), token)}"
                    logger.warning("Bot API getChatMenuButton (%s) -> %s", scope, err_msg)
                    return False, err_msg
                safe_json = _sanitize_menu_api_result(data, token)
                if status == 200 and isinstance(data, dict) and data.get("ok") is True and isinstance(data.get("result"), dict):
                    logger.info("Bot API getChatMenuButton (%s) -> HTTP %d %s", scope, status, safe_json)
                    return True, data["result"]
                logger.warning("Bot API getChatMenuButton (%s) -> HTTP %d %s", scope, status, safe_json)
                desc = data.get("description", f"HTTP {status}") if isinstance(data, dict) else f"HTTP {status}"
                return False, _sanitize_error_text(str(desc), token)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return None, _sanitize_error_text(f"{type(exc).__name__}: {exc}", token)


async def _log_bot_identity_diagnostic(bot_token: str, *, timeout_sec: float = 5.0) -> None:
    """Registra bot_id y @username saneados mediante getMe cuando falla la verificación del botón."""
    token = (bot_token or "").strip()
    if not token:
        return
    client_session_cls = getattr(aiohttp, "ClientSession", None)
    client_timeout_cls = getattr(aiohttp, "ClientTimeout", None)
    if client_session_cls is None or client_timeout_cls is None:
        return
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        async with client_session_cls(timeout=client_timeout_cls(total=timeout_sec)) as session:
            async with session.post(url, json={}, ssl=True) as resp:
                status = int(resp.status)
                data = await resp.json(content_type=None)
                if status == 200 and isinstance(data, dict) and data.get("ok") is True and isinstance(data.get("result"), dict):
                    info = data["result"]
                    bot_id = info.get("id")
                    uname = str(info.get("username") or "").strip()
                    logger.warning(
                        "Diagnóstico getMe tras discrepancia de botón: bot_id=%s username=%s",
                        bot_id,
                        f"@{uname}" if uname else "(sin username)",
                    )
                else:
                    logger.warning("Diagnóstico getMe -> HTTP %d %s", status, _sanitize_menu_api_result(data, token))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Diagnóstico getMe falló: %s", _sanitize_error_text(f"{type(exc).__name__}: {exc}", token))


async def _verify_menu_button_via_bot_api(
    bot_token: str,
    *,
    chat_id: int | None = None,
    expected_enabled: bool,
    expected_text: str = "",
    expected_url: str = "",
) -> tuple[bool | None, str]:
    """Comprueba tras configurar el botón qué devuelve realmente getChatMenuButton (True=ok, False=discrepancia, None=no verificable)."""
    status, res_or_err = await _call_bot_api_get_menu_button(bot_token, chat_id=chat_id)
    scope = f"chat_id={int(chat_id)}" if chat_id is not None and int(chat_id) != 0 else "predeterminado"
    if status is None:
        safe = _sanitize_error_text(str(res_or_err), bot_token)
        logger.warning("No se pudo verificar botón de menú (%s) mediante getChatMenuButton: %s", scope, safe)
        return None, safe
    if status is False or not isinstance(res_or_err, dict):
        safe = _sanitize_error_text(str(res_or_err), bot_token)
        logger.warning("getChatMenuButton (%s) devolvió error al verificar botón de menú: %s", scope, safe)
        return None, safe

    actual_type = str(res_or_err.get("type") or "").strip().lower()
    if expected_enabled:
        actual_text = _normalize_menu_text(str(res_or_err.get("text") or ""))
        web_info = res_or_err.get("web_app")
        actual_url_raw = str(web_info.get("url") or "").strip() if isinstance(web_info, dict) else ""
        try:
            actual_url = normalize_webapp_url(actual_url_raw) if actual_url_raw else ""
        except ValueError:
            actual_url = actual_url_raw
        if actual_type != "web_app":
            return False, f"getChatMenuButton ({scope}) devolvió type={actual_type or 'desconocido'} en lugar de web_app."
        if actual_url != expected_url:
            return False, f"getChatMenuButton ({scope}) devolvió una URL distinta a la configurada."
        if actual_text != expected_text:
            return False, f"getChatMenuButton ({scope}) devolvió texto inesperado ({actual_text!r})."
        return True, "verified"

    if actual_type in {"commands", "default"}:
        return True, "verified"
    return False, f"getChatMenuButton ({scope}) mantuvo type={actual_type or 'desconocido'} tras desactivar Mini App."


async def _verify_menu_button_targets(
    bot_token: str,
    *,
    owner_id: int,
    expected_enabled: bool,
    expected_text: str = "",
    expected_url: str = "",
    repair_owner_override: bool = False,
) -> tuple[bool | None, str]:
    """Verifica el botón predeterminado y, si existe owner_id, el botón efectivo en su chat privado."""
    def_ok, def_msg = await _verify_menu_button_via_bot_api(
        bot_token,
        chat_id=None,
        expected_enabled=expected_enabled,
        expected_text=expected_text,
        expected_url=expected_url,
    )
    if def_ok is not True:
        return def_ok, def_msg

    if int(owner_id or 0) <= 0:
        return True, "verified"

    own_ok, own_msg = await _verify_menu_button_via_bot_api(
        bot_token,
        chat_id=int(owner_id),
        expected_enabled=expected_enabled,
        expected_text=expected_text,
        expected_url=expected_url,
    )
    if own_ok is True:
        return True, "verified"
    if own_ok is None:
        return None, own_msg

    if not repair_owner_override:
        return False, own_msg

    logger.warning(
        "El chat del owner (%s) tenía una configuración específica distinta al predeterminado (%s); sincronizando chat_id explícito.",
        int(owner_id),
        own_msg,
    )
    owner_payload: dict[str, Any]
    if expected_enabled:
        owner_payload = {
            "chat_id": int(owner_id),
            "menu_button": {
                "type": "web_app",
                "text": expected_text,
                "web_app": {"url": expected_url},
            },
        }
    else:
        owner_payload = {
            "chat_id": int(owner_id),
            "menu_button": {"type": "commands"},
        }

    api_ok, api_msg = await _call_bot_api_set_menu_button(bot_token, owner_payload)
    if not api_ok:
        return False, f"No se pudo sobrescribir el botón del chat del owner ({api_msg})."

    return await _verify_menu_button_via_bot_api(
        bot_token,
        chat_id=int(owner_id),
        expected_enabled=expected_enabled,
        expected_text=expected_text,
        expected_url=expected_url,
    )


async def sync_telegram_menu_button(
    app: Any,
    config: Any,
    *,
    webapp_url: str | None = None,
) -> tuple[bool, str]:
    """Sincroniza el botón de menú de la Mini App en Telegram según WEBAPP_ENABLED y WEBAPP_URL.

    - Si WEBAPP_ENABLED=1 y WEBAPP_URL es HTTPS válido: configura MenuButtonWebApp y verifica lectura.
    - Si WEBAPP_ENABLED=0 y existía marcador previo de menú WebApp: restaura MenuButtonCommands y verifica lectura.
    - Si WEBAPP_ENABLED=0 y no había marcador previo: no altera la configuración del bot.
    - Solo devuelve True cuando getChatMenuButton confirma explícitamente el estado esperado.
    """
    enabled = bool(getattr(config, "webapp_enabled", False))
    bot_token = str(getattr(config, "bot_token", "") or "").strip()
    owner_id = int(getattr(config, "owner_id", 0) or 0)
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
                ver_ok, ver_msg = await _verify_menu_button_targets(
                    bot_token,
                    owner_id=owner_id,
                    expected_enabled=False,
                    repair_owner_override=False,
                )
                if ver_ok is True:
                    marker_path.unlink(missing_ok=True)
                    logger.info("Botón de menú de Telegram restaurado y verificado a comandos (Hydrogram nativo).")
                    return True, "reset_hydrogram"
                if ver_ok is None:
                    return False, f"unverified: {ver_msg}"
                logger.warning("Hydrogram no aplicó restauración efectiva (%s); reintentando por Bot API.", ver_msg)

            api_ok, api_msg = await _call_bot_api_set_menu_button(
                bot_token,
                {"menu_button": {"type": "commands"}},
            )
            if api_ok:
                ver_ok, ver_msg = await _verify_menu_button_targets(
                    bot_token,
                    owner_id=owner_id,
                    expected_enabled=False,
                    repair_owner_override=True,
                )
                if ver_ok is True:
                    marker_path.unlink(missing_ok=True)
                    logger.info("Botón de menú de Telegram restaurado y verificado a comandos (Bot API).")
                    return True, "reset_bot_api"
                if ver_ok is None:
                    return False, f"unverified: {ver_msg}"
                logger.warning("Telegram mantuvo botón inesperado tras Bot API reset: %s", ver_msg)
                return False, f"discrepancy: {ver_msg}"

            logger.warning("No se pudo restaurar el botón de menú al desactivar Mini App: %s", api_msg)
            return False, api_msg
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            safe = _sanitize_error_text(str(exc), bot_token)
            logger.warning("Error restaurando botón de menú de Telegram: %s", safe)
            return False, safe

    raw_url = str(webapp_url if webapp_url is not None else (getattr(config, "webapp_url", "") or "")).strip()
    try:
        resolved_webapp_url = _validate_https_webapp_url(raw_url)
    except ValueError as exc:
        msg = f"WEBAPP_URL inválida o no HTTPS; botón de menú WebApp omitido ({exc})."
        logger.warning("%s", msg)
        return False, msg

    if webapp_url is not None and hasattr(config, "webapp_url"):
        config.webapp_url = resolved_webapp_url

    try:
        native_ok = await _try_hydrogram_menu_button(
            app,
            enable=True,
            menu_text=menu_text,
            webapp_url=resolved_webapp_url,
            bot_token=bot_token,
        )
        if native_ok:
            ver_ok, ver_msg = await _verify_menu_button_targets(
                bot_token,
                owner_id=owner_id,
                expected_enabled=True,
                expected_text=menu_text,
                expected_url=resolved_webapp_url,
                repair_owner_override=False,
            )
            if ver_ok is True:
                data_dir.mkdir(parents=True, exist_ok=True)
                marker_path.write_text("active\n", encoding="utf-8")
                logger.info(
                    "Botón de menú WebApp configurado y verificado mediante Hydrogram nativo (%s -> %s).",
                    menu_text,
                    resolved_webapp_url,
                )
                return True, "enabled_hydrogram"
            if ver_ok is None:
                data_dir.mkdir(parents=True, exist_ok=True)
                marker_path.write_text("active\n", encoding="utf-8")
                return False, f"unverified: {ver_msg}"
            logger.warning("Setter nativo Hydrogram no reflejó cambio en getChatMenuButton (%s); usando fallback Bot API.", ver_msg)

        payload = {
            "menu_button": {
                "type": "web_app",
                "text": menu_text,
                "web_app": {"url": resolved_webapp_url},
            }
        }
        api_ok, api_msg = await _call_bot_api_set_menu_button(bot_token, payload)
        if api_ok:
            ver_ok, ver_msg = await _verify_menu_button_targets(
                bot_token,
                owner_id=owner_id,
                expected_enabled=True,
                expected_text=menu_text,
                expected_url=resolved_webapp_url,
                repair_owner_override=True,
            )
            if ver_ok is True:
                data_dir.mkdir(parents=True, exist_ok=True)
                marker_path.write_text("active\n", encoding="utf-8")
                logger.info(
                    "Botón de menú WebApp configurado y verificado mediante Telegram Bot API (%s -> %s).",
                    menu_text,
                    resolved_webapp_url,
                )
                return True, "enabled_bot_api"
            if ver_ok is None:
                data_dir.mkdir(parents=True, exist_ok=True)
                marker_path.write_text("active\n", encoding="utf-8")
                return False, f"unverified: {ver_msg}"
            logger.warning("Bot API setChatMenuButton respondió ok pero getChatMenuButton falló verificación: %s", ver_msg)
            await _log_bot_identity_diagnostic(bot_token)
            return False, f"discrepancy: {ver_msg}"

        logger.warning("No se pudo configurar el botón de menú WebApp en Telegram: %s", api_msg)
        return False, api_msg
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        safe = _sanitize_error_text(str(exc), bot_token)
        logger.warning("Error configurando botón de menú WebApp en Telegram: %s", safe)
        return False, safe


def format_webapp_ready_message(
    webapp_url: str,
    *,
    menu_ok: bool,
    menu_reason: str = "",
    direct_https: bool = False,
) -> str:
    """Construye el aviso al owner reflejando fielmente si el botón de menú quedó confirmado."""
    prefix = "Mini App lista (HTTPS directo)" if direct_https else "Mini App lista (HTTPS)"
    if menu_ok:
        return f"{prefix}: {webapp_url}\nBotón de menú actualizado automáticamente."
    raw_reason = str(menu_reason or "").strip()
    if raw_reason.startswith("unverified:"):
        detail = (raw_reason[len("unverified:") :].strip() or "no verificable")[:180]
        return (
            f"{prefix}: {webapp_url}\n"
            f"Aviso: configuración de botón enviada, pero no se pudo verificar ({detail})."
        )
    detail = (raw_reason or "error desconocido")[:180]
    return (
        f"{prefix}: {webapp_url}\n"
        f"Aviso: no se pudo actualizar el botón de menú automáticamente ({detail})."
    )


def log_webapp_ready_status(
    webapp_url: str,
    *,
    menu_ok: bool,
    menu_reason: str = "",
    direct_https: bool = False,
) -> str:
    """Registra internamente la URL HTTPS y el resultado real de sincronización sin enviar mensajes al chat."""
    msg = format_webapp_ready_message(
        webapp_url,
        menu_ok=menu_ok,
        menu_reason=menu_reason,
        direct_https=direct_https,
    )
    single_line = msg.replace("\n", " | ")
    if menu_ok:
        logger.info("%s", single_line)
    else:
        logger.warning("%s", single_line)
    return msg


async def apply_tunnel_webapp_url_and_sync_menu(
    app: Any,
    config: Any,
    webapp_api: Any,
    public_url: str,
) -> tuple[bool, str, bool, str]:
    """Propaga la URL pública del túnel a config/CORS, sincroniza el botón y registra el estado en logs."""
    base_or_full = str(public_url or "").strip().rstrip("/")
    target_webapp_url = base_or_full if base_or_full.endswith("/webapp") else f"{base_or_full}/webapp"
    bot_token = str(getattr(config, "bot_token", "") or "").strip()
    try:
        normalized = webapp_api.set_allowed_origin(target_webapp_url)
    except ValueError as url_exc:
        safe_url_err = _sanitize_error_text(str(url_exc), bot_token)
        logger.warning("URL del túnel rechazada por validación: %s", safe_url_err)
        return False, "", False, safe_url_err

    if hasattr(config, "webapp_url"):
        config.webapp_url = normalized

    menu_ok = False
    menu_reason = ""
    try:
        menu_ok, menu_reason = await sync_telegram_menu_button(app, config, webapp_url=normalized)
    except asyncio.CancelledError:
        raise
    except Exception as btn_exc:
        menu_reason = _sanitize_error_text(str(btn_exc), bot_token)
        logger.warning("No se pudo actualizar botón de menú tras iniciar cloudflared: %s", menu_reason)

    log_webapp_ready_status(
        normalized,
        menu_ok=menu_ok,
        menu_reason=menu_reason,
        direct_https=False,
    )

    return True, normalized, menu_ok, menu_reason

