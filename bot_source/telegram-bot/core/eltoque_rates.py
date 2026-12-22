"""Cliente ligero para la API Tasas v2 de elTOQUE (informal, cripto, bancos/BCC e histórico)."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from core.incident_reporter import redact_secrets

logger = logging.getLogger(__name__)

ELTOQUE_API_BASE_URL = "https://tasas.eltoque.com"
ELTOQUE_DOCS_URL = "https://tasas.eltoque.com/docs"
ELTOQUE_TOKEN_URL = "https://tasas-token.eltoque.com/"
_HAVANA_TZ = ZoneInfo("America/Havana")

_LIVE_CACHE_TTL_SEC = 60.0
_HISTORY_CACHE_TTL_SEC = 900.0
_DEFAULT_TIMEOUT_SEC = 12.0

_CURRENCY_ALIASES: dict[str, str] = {
    "USDT": "USDT_TRC20",
    "USDT_TRC20": "USDT_TRC20",
    "TRC20": "USDT_TRC20",
    "ECU": "EUR",
    "EURO": "EUR",
    "DOLAR": "USD",
    "DOLLAR": "USD",
    "CLASICA": "CLA",
    "CLÁSICA": "CLA",
    "CLA": "CLA",
    "ZELLE": "ZELLE",
    "BITCOIN": "BTC",
    "TRON": "TRX",
}

_CONV_NUMBER_FIRST_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*([A-Za-zÁÉÍÓÚáéíóú0-9_-]{2,15})?\s*$")
_CONV_CODE_FIRST_RE = re.compile(r"^\s*([A-Za-zÁÉÍÓÚáéíóú0-9_-]{2,15})\s+(\d+(?:[.,]\d+)?)\s*$")


class ElToqueApiError(RuntimeError):
    """Error seguro de consulta contra la API de elTOQUE sin exponer la Clave API."""

    def __init__(self, message: str, *, status_code: int = 0, retry_after: int = 0) -> None:
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.retry_after = max(0, int(retry_after or 0))


def sanitize_eltoque_error(raw: str, token: str = "") -> str:
    txt = str(raw or "")
    tok = (token or "").strip()
    if tok:
        txt = txt.replace(tok, "[REDACTED]")
    return redact_secrets(txt, extra_secrets=[tok] if tok else None)[:300]


def mask_token_preview(token: str) -> str:
    clean = (token or "").strip()
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}...{clean[-4:]}"


def normalize_currency_code(raw: str) -> str:
    cleaned = (raw or "").strip().upper()
    if not cleaned:
        return ""
    return _CURRENCY_ALIASES.get(cleaned, cleaned)


def parse_conversion_query(raw_text: str) -> tuple[float, str] | None:
    """Interpreta consultas tipo '100 USD', '50000 CUP', '100' o 'USD 100'."""
    cleaned = " ".join((raw_text or "").strip().split())
    if not cleaned:
        return None
    m1 = _CONV_NUMBER_FIRST_RE.match(cleaned)
    if m1:
        amount = float(m1.group(1).replace(",", "."))
        code = normalize_currency_code(m1.group(2) or "USD")
        if amount > 0 and amount <= 1_000_000_000:
            return amount, code
        return None
    m2 = _CONV_CODE_FIRST_RE.match(cleaned)
    if m2:
        code = normalize_currency_code(m2.group(1))
        amount = float(m2.group(2).replace(",", "."))
        if amount > 0 and amount <= 1_000_000_000:
            return amount, code
    return None


def _fmt_num(val: Any, decimals: int = 2) -> str:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val or "-")
    if abs(num - round(num)) < 0.005:
        return f"{int(round(num)):,}".replace(",", " ")
    formatted = f"{num:,.{decimals}f}".rstrip("0").rstrip(".")
    return formatted.replace(",", " ")


class ElToqueRatesClient:
    """Cliente con caché y control de rate-limit para https://tasas.eltoque.com."""

    def __init__(
        self,
        *,
        base_url: str = ELTOQUE_API_BASE_URL,
        live_ttl_sec: float = _LIVE_CACHE_TTL_SEC,
        history_ttl_sec: float = _HISTORY_CACHE_TTL_SEC,
        timeout_sec: float = _DEFAULT_TIMEOUT_SEC,
    ) -> None:
        self.base_url = (base_url or ELTOQUE_API_BASE_URL).strip().rstrip("/")
        self.live_ttl_sec = max(1.0, float(live_ttl_sec))
        self.history_ttl_sec = max(1.0, float(history_ttl_sec))
        self.timeout_sec = max(2.0, float(timeout_sec))
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._rate_limited_until: float = 0.0

    def clear_cache(self) -> None:
        self._cache.clear()
        self._rate_limited_until = 0.0

    def _request_json_sync(self, path: str, token: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        clean_token = (token or "").strip()
        if not clean_token or any(ch.isspace() for ch in clean_token):
            raise ElToqueApiError("Falta la Clave API de elTOQUE.", status_code=401)

        now_mono = time.monotonic()
        if now_mono < self._rate_limited_until:
            wait_sec = max(1, int(self._rate_limited_until - now_mono) + 1)
            raise ElToqueApiError(
                f"Límite temporal de peticiones alcanzado. Reintenta en {wait_sec}s.",
                status_code=429,
                retry_after=wait_sec,
            )

        url = f"{self.base_url}{path}"
        if params:
            filtered = {k: str(v) for k, v in params.items() if v is not None and str(v).strip()}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"

        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {clean_token}",
                "Accept": "application/json",
                "User-Agent": "HydroCompress-Bot/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw_bytes = resp.read(512 * 1024)
                payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                if not isinstance(payload, dict):
                    raise ElToqueApiError("Respuesta inesperada de la API de elTOQUE (JSON inválido).")
                return payload
        except urllib.error.HTTPError as exc:
            body_txt = ""
            try:
                body_txt = exc.read(4096).decode("utf-8", errors="replace")
            except OSError as read_exc:
                logger.debug("No se pudo leer cuerpo de error HTTP %s de elTOQUE: %s", exc.code, read_exc)
            code = int(exc.code or 0)
            if code in {401, 403}:
                raise ElToqueApiError(
                    "Clave API de elTOQUE inválida, revocada o expirada.",
                    status_code=code,
                ) from exc
            if code == 422:
                raise ElToqueApiError(
                    "La Clave API de elTOQUE no tiene un formato válido.",
                    status_code=422,
                ) from exc
            if code == 429:
                retry_raw = str(exc.headers.get("Retry-After") or "").strip() if exc.headers else ""
                retry_sec = int(retry_raw) if retry_raw.isdigit() else 60
                retry_sec = max(1, min(300, retry_sec))
                self._rate_limited_until = time.monotonic() + retry_sec
                raise ElToqueApiError(
                    f"Límite de peticiones de elTOQUE superado. Espera {retry_sec}s.",
                    status_code=429,
                    retry_after=retry_sec,
                ) from exc
            safe_detail = sanitize_eltoque_error(body_txt or str(exc), clean_token)
            raise ElToqueApiError(
                f"elTOQUE respondió HTTP {code}: {safe_detail}",
                status_code=code,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            safe_msg = sanitize_eltoque_error(str(exc), clean_token)
            raise ElToqueApiError(f"Error consultando elTOQUE: {safe_msg}") from exc

    async def _get_cached(
        self,
        cache_key: str,
        ttl_sec: float,
        path: str,
        token: str,
        params: dict[str, str] | None = None,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if not force_refresh and cached is not None and (now - cached[0]) < ttl_sec:
            return cached[1], True
        data = await asyncio.to_thread(self._request_json_sync, path, token, params)
        self._cache[cache_key] = (time.monotonic(), data)
        return data, False

    async def fetch_informal_rates(self, token: str, *, force_refresh: bool = False) -> tuple[dict[str, Any], bool]:
        return await self._get_cached(
            "v2:tasas",
            self.live_ttl_sec,
            "/v2/tasas",
            token,
            force_refresh=force_refresh,
        )

    async def fetch_formal_rates(self, token: str, *, force_refresh: bool = False) -> tuple[dict[str, Any], bool]:
        return await self._get_cached(
            "v2:tasas-formales",
            self.live_ttl_sec,
            "/v2/tasas-formales",
            token,
            force_refresh=force_refresh,
        )

    async def fetch_history(
        self,
        token: str,
        *,
        moneda: str = "USD",
        days: int = 7,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        clean_code = normalize_currency_code(moneda or "USD") or "USD"
        safe_days = max(2, min(92, int(days or 7)))
        today_hav = datetime.now(_HAVANA_TZ).date()
        desde = (today_hav - timedelta(days=safe_days - 1)).isoformat()
        hasta = today_hav.isoformat()
        return await self._get_cached(
            f"v2:historico:{clean_code}:{safe_days}:{hasta}",
            self.history_ttl_sec,
            "/v2/historico",
            token,
            params={"moneda": clean_code, "desde": desde, "hasta": hasta},
            force_refresh=force_refresh,
        )


def format_informal_message(
    data: dict[str, Any],
    *,
    from_cache: bool = False,
    conversion: tuple[float, str] | None = None,
) -> str:
    fecha = html.escape(str(data.get("fecha") or "-"))
    hora = html.escape(str(data.get("hora") or "-"))
    tasas = list(data.get("tasas") or [])

    divisas = [t for t in tasas if str(t.get("tipo") or "").lower() != "cripto"]
    criptos = [t for t in tasas if str(t.get("tipo") or "").lower() == "cripto"]

    cache_tag = " · caché" if from_cache else ""
    lines = [
        "💱 <b>Tasas de cambio en Cuba (elTOQUE v2)</b>",
        f"🕒 {fecha} {hora} (La Habana{cache_tag})",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    if conversion is not None:
        amount, code = conversion
        lines.append("🧮 <b>Conversión rápida</b>")
        if code == "CUP":
            shown = 0
            for item in tasas:
                cur_code = str(item.get("moneda") or "").upper()
                if cur_code not in {"USD", "EUR", "ZELLE", "CAD", "USDT_TRC20"}:
                    continue
                try:
                    rate = float(item.get("valor") or 0)
                except (TypeError, ValueError):
                    rate = 0.0
                if rate > 0:
                    eq = amount / rate
                    lines.append(f"• {_fmt_num(amount)} CUP ≈ <b>{_fmt_num(eq)} {html.escape(cur_code)}</b>")
                    shown += 1
            if not shown:
                lines.append("• Sin tasas disponibles para convertir desde CUP.")
        else:
            match = next((t for t in tasas if str(t.get("moneda") or "").upper() == code), None)
            if match is not None:
                try:
                    rate = float(match.get("valor") or 0)
                except (TypeError, ValueError):
                    rate = 0.0
                if rate > 0:
                    total_cup = amount * rate
                    lines.append(
                        f"• {_fmt_num(amount)} <b>{html.escape(code)}</b> ≈ <b>{_fmt_num(total_cup)} CUP</b> "
                        f"<i>(1 {html.escape(code)} = {_fmt_num(rate)} CUP)</i>"
                    )
                else:
                    lines.append(f"• Tasa no disponible para {html.escape(code)}.")
            else:
                lines.append(f"• Moneda <code>{html.escape(code)}</code> no publicada actualmente.")
        lines.append("━━━━━━━━━━━━━━━━━━━━")

    if divisas:
        lines.append("💵 <b>Divisas y pagos digitales</b>")
        for item in divisas:
            code = html.escape(str(item.get("moneda") or "?"))
            name = html.escape(str(item.get("nombre") or ""))
            val = _fmt_num(item.get("valor"))
            calc = html.escape(str(item.get("calculo") or "mediana"))
            label = f"{code} ({name})" if name else code
            lines.append(f"• <b>{code}</b>: <code>{val} CUP</code> <i>({calc})</i>" if not name else f"• <b>{label}</b>: <code>{val} CUP</code> <i>({calc})</i>")

    if criptos:
        lines.append("")
        lines.append("🪙 <b>Criptomonedas</b>")
        for item in criptos:
            code = html.escape(str(item.get("moneda") or "?"))
            val = _fmt_num(item.get("valor"))
            calc = html.escape(str(item.get("calculo") or "mediana"))
            lines.append(f"• <b>{code}</b>: <code>{val} CUP</code> <i>({calc})</i>")

    if not divisas and not criptos:
        lines.append("<i>No hay tasas publicadas en esta ventana.</i>")

    lines.append("")
    lines.append('<i>Fuente: <a href="https://eltoque.com">elTOQUE</a> (valores referenciales del mercado informal).</i>')
    return "\n".join(lines)[:4000]


def format_formal_message(data: dict[str, Any], *, from_cache: bool = False) -> str:
    fecha_q = html.escape(str(data.get("fecha_consulta") or "-"))
    cache_tag = " · caché" if from_cache else ""
    lines = [
        "🏦 <b>Tasas formales y BCC (elTOQUE v2)</b>",
        f"📅 Consulta: {fecha_q}{cache_tag}",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    bcc = data.get("oficial_bcc") or {}
    bcc_tasas = bcc.get("tasas") or {}
    if isinstance(bcc_tasas, dict) and bcc_tasas:
        bcc_fecha = html.escape(str(bcc.get("fecha") or "-"))
        lines.append(f"🏛 <b>Oficial BCC</b> <i>({bcc_fecha})</i>")
        for code, info in list(bcc_tasas.items())[:8]:
            if not isinstance(info, dict):
                continue
            tasa = _fmt_num(info.get("tasa"))
            pob = info.get("tasa_poblacion")
            pob_txt = f" · población: <code>{_fmt_num(pob)}</code>" if pob is not None else ""
            lines.append(f"• <b>{html.escape(str(code))}</b>: <code>{tasa} CUP</code>{pob_txt}")
        lines.append("")

    instituciones = list(data.get("instituciones") or [])
    if instituciones:
        lines.append("🏢 <b>Bancos y CADECA</b>")
        for inst in instituciones[:10]:
            if not isinstance(inst, dict):
                continue
            nombre = html.escape(str(inst.get("nombre") or inst.get("id") or "Institución"))
            modalidad = str(inst.get("modalidad") or "").strip()
            fecha_inst = html.escape(str(inst.get("fecha") or "-"))
            title = f"{nombre} ({html.escape(modalidad)})" if modalidad else nombre
            lines.append(f"<b>{title}</b> <i>[{fecha_inst}]</i>")
            tasas_map = inst.get("tasas") or {}
            if isinstance(tasas_map, dict):
                parts: list[str] = []
                for code, cv in list(tasas_map.items())[:5]:
                    if isinstance(cv, dict):
                        parts.append(
                            f"{html.escape(str(code))}: C <code>{_fmt_num(cv.get('compra'))}</code> / "
                            f"V <code>{_fmt_num(cv.get('venta'))}</code>"
                        )
                if parts:
                    lines.append("  " + " | ".join(parts))

    lines.append("")
    lines.append('<i>Fuente: <a href="https://eltoque.com">elTOQUE</a> (datos recopilados de instituciones cubanas).</i>')
    return "\n".join(lines)[:4000]


def format_history_message(
    data: dict[str, Any],
    *,
    moneda: str = "USD",
    days: int = 7,
    from_cache: bool = False,
) -> str:
    desde = html.escape(str(data.get("desde") or "-"))
    hasta = html.escape(str(data.get("hasta") or "-"))
    monedas = list(data.get("monedas") or [])
    target = normalize_currency_code(moneda or "USD")
    selected = next(
        (m for m in monedas if str(m.get("moneda") or "").upper() == target),
        monedas[0] if monedas else None,
    )
    cache_tag = " · caché" if from_cache else ""
    lines = [
        f"📈 <b>Histórico {html.escape(target)} ({int(days)} días · elTOQUE v2)</b>",
        f"🗓 {desde} → {hasta} (America/Havana{cache_tag})",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    if not selected or not selected.get("dias"):
        lines.append("<i>Sin registros históricos para esta moneda en el rango consultado.</i>")
    else:
        dias = list(selected.get("dias") or [])
        prev_val: float | None = None
        rows: list[str] = []
        for entry in dias[-14:]:
            d_str = html.escape(str(entry.get("fecha") or "-"))
            raw_val = entry.get("valor")
            calc = html.escape(str(entry.get("calculo") or "mediana"))
            diff_txt = ""
            try:
                cur_val = float(raw_val)
                if prev_val is not None:
                    delta = cur_val - prev_val
                    if abs(delta) >= 0.01:
                        sign = "+" if delta > 0 else ""
                        diff_txt = f" ({sign}{_fmt_num(delta)})"
                prev_val = cur_val
            except (TypeError, ValueError):
                pass
            rows.append(f"• {d_str}: <code>{_fmt_num(raw_val)} CUP</code>{diff_txt} <i>[{calc}]</i>")
        lines.extend(rows)

    lines.append("")
    lines.append('<i>Fuente: <a href="https://eltoque.com">elTOQUE</a> (cierre diario 07:00 La Habana).</i>')
    return "\n".join(lines)[:4000]
