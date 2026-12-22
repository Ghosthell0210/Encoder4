"""Pruebas unitarias y de integración HTTP real para /tasas, /settasas y cliente elTOQUE v2."""

from __future__ import annotations

import asyncio
import importlib
import json
import re
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_stubs_if_missing() -> None:
    def _has(name: str) -> bool:
        try:
            importlib.import_module(name)
            return True
        except ImportError:
            return False

    if not _has("dotenv"):
        mod = types.ModuleType("dotenv")
        mod.load_dotenv = lambda *a, **kw: None  # type: ignore[attr-defined]
        sys.modules["dotenv"] = mod

    if not _has("aiosqlite"):
        mod = types.ModuleType("aiosqlite")
        mod.Row = object  # type: ignore[attr-defined]
        mod.Connection = object  # type: ignore[attr-defined]
        sys.modules["aiosqlite"] = mod

    if not _has("psutil"):
        mod = types.ModuleType("psutil")
        mod.Error = Exception  # type: ignore[attr-defined]
        mod.cpu_percent = lambda interval=None: 10.0  # type: ignore[attr-defined]
        mod.virtual_memory = lambda: types.SimpleNamespace(used=1024**3, total=4 * 1024**3)  # type: ignore[attr-defined]
        sys.modules["psutil"] = mod

    if not _has("hydrogram.types"):
        hydro = types.ModuleType("hydrogram")
        hydro.__path__ = []  # type: ignore[attr-defined]
        enums = types.ModuleType("hydrogram.enums")
        errors = types.ModuleType("hydrogram.errors")
        htypes = types.ModuleType("hydrogram.types")
        enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")  # type: ignore[attr-defined]
        errors.BadRequest = type("BadRequest", (Exception,), {})  # type: ignore[attr-defined]
        errors.FloodWait = type("FloodWait", (Exception,), {})  # type: ignore[attr-defined]
        errors.MessageNotModified = type("MessageNotModified", (Exception,), {})  # type: ignore[attr-defined]

        class _Btn:
            def __init__(self, text: str = "", callback_data: str = "", url: str = "") -> None:
                self.text = text
                self.callback_data = callback_data
                self.url = url

        class _Markup:
            def __init__(self, inline_keyboard: list[list[_Btn]] | None = None) -> None:
                self.inline_keyboard = inline_keyboard or []

        class _P:
            def __init__(self, *a: object, **kw: object) -> None:
                pass

        htypes.InlineKeyboardButton = _Btn  # type: ignore[attr-defined]
        htypes.InlineKeyboardMarkup = _Markup  # type: ignore[attr-defined]
        htypes.Message = _P  # type: ignore[attr-defined]
        htypes.CallbackQuery = _P  # type: ignore[attr-defined]

        flt = types.SimpleNamespace(
            command=lambda cmds: ("command", tuple(cmds)),
            regex=lambda pat: ("regex", pat),
        )
        hydro.Client = _P  # type: ignore[attr-defined]
        hydro.filters = flt  # type: ignore[attr-defined]
        hydro.enums = enums  # type: ignore[attr-defined]
        hydro.errors = errors  # type: ignore[attr-defined]
        hydro.types = htypes  # type: ignore[attr-defined]
        sys.modules["hydrogram"] = hydro
        sys.modules["hydrogram.enums"] = enums
        sys.modules["hydrogram.errors"] = errors
        sys.modules["hydrogram.types"] = htypes


_ensure_stubs_if_missing()

from config import BotConfig  # noqa: E402
from core.database import is_safe_backup_setting_key  # noqa: E402
from core.eltoque_rates import (  # noqa: E402
    ElToqueApiError,
    ElToqueRatesClient,
    format_formal_message,
    format_history_message,
    format_informal_message,
    parse_conversion_query,
)
from core.incident_reporter import redact_secrets  # noqa: E402
from handlers.rates_handlers import register_rates_handlers  # noqa: E402


class _MockElToqueServer:
    def __init__(self, valid_token: str) -> None:
        self.valid_token = valid_token
        self.calls: list[str] = []
        self.force_429 = False
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                auth = str(self.headers.get("Authorization") or "")
                parsed = urlparse(self.path)
                parent.calls.append(self.path)
                if auth != f"Bearer {parent.valid_token}":
                    self._send_json(401, {"msg": "Invalid or missing Authorization Header"})
                    return
                if parent.force_429:
                    self._send_json(
                        429,
                        {"error": "Has superado el límite de peticiones", "limit": "60 per 1 minute"},
                        extra_headers={"Retry-After": "12"},
                    )
                    return

                if parsed.path == "/v2/tasas":
                    self._send_json(
                        200,
                        {
                            "fecha": "2026-12-22",
                            "hora": "09:15:00",
                            "zona_horaria": "America/Havana",
                            "ventana": {"desde": "2026-12-21 09:15:00", "hasta": "2026-12-22 09:15:00"},
                            "tasas": [
                                {"moneda": "USD", "nombre": "Dólar estadounidense", "tipo": "divisa", "valor": 665.0, "calculo": "mediana"},
                                {"moneda": "EUR", "nombre": "Euro", "tipo": "divisa", "valor": 770.0, "calculo": "mediana"},
                                {"moneda": "ZELLE", "nombre": "Zelle", "tipo": "metodo_pago", "valor": 657.5, "calculo": "ema"},
                                {"moneda": "USDT_TRC20", "nombre": "USDT (TRC20)", "tipo": "cripto", "valor": 655.0, "calculo": "ema"},
                            ],
                        },
                    )
                    return

                if parsed.path == "/v2/tasas-formales":
                    self._send_json(
                        200,
                        {
                            "fecha_consulta": "2026-12-22",
                            "oficial_bcc": {
                                "fecha": "2026-12-22",
                                "tasas": {"USD": {"tasa": 592.0, "tasa_poblacion": 592.0}},
                            },
                            "instituciones": [
                                {
                                    "id": "bandec",
                                    "nombre": "BANDEC",
                                    "modalidad": None,
                                    "fecha": "2026-12-22",
                                    "tasas": {"USD": {"compra": 580.16, "venta": 603.84}},
                                }
                            ],
                        },
                    )
                    return

                if parsed.path == "/v2/historico":
                    qs = parse_qs(parsed.query)
                    moneda = (qs.get("moneda") or ["USD"])[0]
                    desde = (qs.get("desde") or ["2026-12-16"])[0]
                    hasta = (qs.get("hasta") or ["2026-12-22"])[0]
                    self._send_json(
                        200,
                        {
                            "desde": desde,
                            "hasta": hasta,
                            "zona_horaria": "America/Havana",
                            "monedas": [
                                {
                                    "moneda": moneda,
                                    "nombre": moneda,
                                    "tipo": "divisa",
                                    "dias": [
                                        {"fecha": "2026-12-20", "valor": 660.0, "calculo": "mediana", "mediana": 660.0},
                                        {"fecha": "2026-12-21", "valor": 662.0, "calculo": "mediana", "mediana": 662.0},
                                        {"fecha": "2026-12-22", "valor": 665.0, "calculo": "mediana", "mediana": 665.0},
                                    ],
                                }
                            ],
                        },
                    )
                    return

                self._send_json(404, {"error": "not found"})

            def _send_json(self, code: int, payload: dict[str, object], extra_headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class _FakeMessage:
    def __init__(self, text: str, user_id: int) -> None:
        self.text = text
        self.from_user = types.SimpleNamespace(id=user_id, username=f"user{user_id}", first_name="Test")
        self.replies: list[dict[str, object]] = []
        self.deleted = False

    async def reply_text(self, text: str, **kwargs: object) -> _FakeMessage:
        msg = _FakeMessage(text, 0)
        msg.replies.append({"text": text, **kwargs})
        self.replies.append({"text": text, **kwargs, "msg": msg})
        return msg

    async def edit_text(self, text: str, **kwargs: object) -> _FakeMessage:
        self.text = text
        self.replies.append({"text": text, **kwargs})
        return self

    async def delete(self) -> None:
        self.deleted = True


class _FakeCallback:
    def __init__(self, data: str, user_id: int, message: _FakeMessage) -> None:
        self.data = data
        self.from_user = types.SimpleNamespace(id=user_id, username=f"user{user_id}", first_name="Test")
        self.message = message
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text: str = "", show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


class _FakeApp:
    def __init__(self) -> None:
        self.msg_handlers: list[tuple[object, object]] = []
        self.cb_handlers: list[tuple[object, object]] = []

    def on_message(self, flt: object):
        def _dec(fn):
            self.msg_handlers.append((flt, fn))
            return fn
        return _dec

    def on_callback_query(self, flt: object):
        def _dec(fn):
            self.cb_handlers.append((flt, fn))
            return fn
        return _dec


class _FakeDB:
    def __init__(self, *, authorized_ids: set[int]) -> None:
        self.authorized_ids = authorized_ids
        self.settings: dict[str, str] = {}

    async def is_authorized(self, user_id: int, owner_id: int) -> bool:
        return int(user_id) == int(owner_id) or int(user_id) in self.authorized_ids

    async def get_setting(self, key: str, default: str = "") -> str:
        return self.settings.get(key, default)

    async def set_setting(self, key: str, value: str) -> None:
        self.settings[key] = value


class ElToqueRatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token = "dummy_jwt_token_value_1234567890abcdef"
        self.srv = _MockElToqueServer(self.token)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cfg = BotConfig(
            api_id=123456,
            api_hash="0" * 32,
            bot_token="999999:DUMMY_BOT_SECRET_ABC123",
            owner_id=1001,
            base_dir=root,
            bin_dir=root / "bin",
            data_dir=root / "data",
            workspace_dir=root / "data" / "workspace",
            work_dir=root / "temp_work",
            links_dir=root / "temp_links",
            db_path=root / "data" / "bot.db",
            eltoque_api_token="",
        )

    def tearDown(self) -> None:
        self.srv.close()
        self.tmp.cleanup()

    def test_conversion_query_and_secret_backup_exclusion(self) -> None:
        self.assertEqual(parse_conversion_query("100 USD"), (100.0, "USD"))
        self.assertEqual(parse_conversion_query("50000 cup"), (50000.0, "CUP"))
        self.assertEqual(parse_conversion_query("25 usdt"), (25.0, "USDT_TRC20"))
        self.assertEqual(parse_conversion_query("15.5 ecu"), (15.5, "EUR"))
        self.assertIsNone(parse_conversion_query("bancos"))

        self.assertFalse(is_safe_backup_setting_key("eltoque_api_token"))
        redacted = redact_secrets(f"ELTOQUE_API_TOKEN={self.token}")
        self.assertNotIn(self.token, redacted)

    def test_real_http_endpoints_cache_and_rate_limit_protection(self) -> None:
        client = ElToqueRatesClient(base_url=self.srv.base_url, live_ttl_sec=60.0, history_ttl_sec=900.0)

        # 1) Informales + caché 60s + force_refresh
        data1, cached1 = asyncio.run(client.fetch_informal_rates(self.token))
        self.assertFalse(cached1)
        data2, cached2 = asyncio.run(client.fetch_informal_rates(self.token))
        self.assertTrue(cached2)
        self.assertEqual(len(self.srv.calls), 1)
        _, cached3 = asyncio.run(client.fetch_informal_rates(self.token, force_refresh=True))
        self.assertFalse(cached3)
        self.assertEqual(len(self.srv.calls), 2)

        msg_inf = format_informal_message(data1, conversion=(100.0, "USD"))
        self.assertIn("66 500 CUP", msg_inf)
        self.assertIn("USDT_TRC20", msg_inf)
        self.assertIn("elTOQUE", msg_inf)

        msg_cup = format_informal_message(data1, conversion=(66500.0, "CUP"))
        self.assertIn("100 USD", msg_cup)

        # 2) Formales / BCC
        formal_data, _ = asyncio.run(client.fetch_formal_rates(self.token))
        msg_formal = format_formal_message(formal_data)
        self.assertIn("Oficial BCC", msg_formal)
        self.assertIn("BANDEC", msg_formal)

        # 3) Histórico
        hist_data, _ = asyncio.run(client.fetch_history(self.token, moneda="USD", days=7))
        msg_hist = format_history_message(hist_data, moneda="USD", days=7)
        self.assertIn("665 CUP", msg_hist)
        self.assertIn("(+3)", msg_hist)

        # 4) Token inválido -> 401 sin filtrar token en excepción
        with self.assertRaises(ElToqueApiError) as exc_401:
            asyncio.run(client.fetch_informal_rates("bad_token_abc_999999", force_refresh=True))
        self.assertEqual(exc_401.exception.status_code, 401)
        self.assertNotIn("bad_token_abc_999999", str(exc_401.exception))

        # 5) 429 Retry-After activa cooldown local
        self.srv.force_429 = True
        calls_before = len(self.srv.calls)
        with self.assertRaises(ElToqueApiError) as exc_429:
            asyncio.run(client.fetch_informal_rates(self.token, force_refresh=True))
        self.assertEqual(exc_429.exception.status_code, 429)
        self.assertEqual(exc_429.exception.retry_after, 12)
        with self.assertRaises(ElToqueApiError) as exc_cooldown:
            asyncio.run(client.fetch_formal_rates(self.token, force_refresh=True))
        self.assertEqual(exc_cooldown.exception.status_code, 429)
        self.assertEqual(len(self.srv.calls), calls_before + 1)

    def test_handlers_tasas_settasas_auth_and_callbacks(self) -> None:
        fake_app = _FakeApp()
        fake_db = _FakeDB(authorized_ids={2002})
        client = ElToqueRatesClient(base_url=self.srv.base_url)
        register_rates_handlers(fake_app, self.cfg, db=fake_db, rates_client=client)  # type: ignore[arg-type]

        cmd_tasas = next(fn for flt, fn in fake_app.msg_handlers if flt == ("command", ("tasas", "eltoque")))
        cmd_settasas = next(fn for flt, fn in fake_app.msg_handlers if flt == ("command", ("settasas",)))
        cb_tasas = fake_app.cb_handlers[0][1]

        # Usuario no autorizado bloqueado en /tasas y no-owner bloqueado en /settasas
        unauth_msg = _FakeMessage("/tasas", user_id=9999)
        asyncio.run(cmd_tasas(fake_app, unauth_msg))
        self.assertEqual(unauth_msg.replies, [])

        non_owner_set = _FakeMessage(f"/settasas {self.token}", user_id=2002)
        asyncio.run(cmd_settasas(fake_app, non_owner_set))
        self.assertEqual(fake_db.settings.get("eltoque_api_token", ""), "")
        self.assertFalse(non_owner_set.deleted)

        # Sin token, /tasas muestra enlace de registro gratuito
        no_tok_msg = _FakeMessage("/tasas", user_id=2002)
        asyncio.run(cmd_tasas(fake_app, no_tok_msg))
        self.assertIn("tasas-token.eltoque.com", str(no_tok_msg.replies[-1]["text"]))

        # Owner configura token con /settasas -> borra mensaje y oculta token en respuesta
        owner_set = _FakeMessage(f"/settasas {self.token}", user_id=1001)
        asyncio.run(cmd_settasas(fake_app, owner_set))
        self.assertTrue(owner_set.deleted)
        self.assertEqual(fake_db.settings["eltoque_api_token"], self.token)
        self.assertNotIn(self.token, str(owner_set.replies[-1]["text"]))

        # Usuario autorizado ejecuta /tasas 100 USD + cambia pestaña a Bancos/BCC e Histórico EUR
        user_msg = _FakeMessage("/tasas 100 USD", user_id=2002)
        asyncio.run(cmd_tasas(fake_app, user_msg))
        wait_msg = user_msg.replies[0]["msg"]
        assert isinstance(wait_msg, _FakeMessage)
        final_reply = wait_msg.replies[-1]
        self.assertIn("66 500 CUP", str(final_reply["text"]))

        kb = final_reply["reply_markup"]
        cb_formal_data = kb.inline_keyboard[0][1].callback_data  # type: ignore[union-attr]
        m_id = re.match(r"^eltoq:([^:]+):", cb_formal_data)
        self.assertIsNotNone(m_id)
        view_id = m_id.group(1)  # type: ignore[union-attr]

        cb1 = _FakeCallback(f"eltoq:{view_id}:tab:formal", user_id=2002, message=wait_msg)
        asyncio.run(cb_tasas(fake_app, cb1))
        self.assertIn("BANDEC", wait_msg.text)

        cb2 = _FakeCallback(f"eltoq:{view_id}:cur:EUR", user_id=2002, message=wait_msg)
        asyncio.run(cb_tasas(fake_app, cb2))
        self.assertIn("Histórico EUR", wait_msg.text)

        # Otro usuario (no dueño de la vista) no puede manipular esos botones
        cb_other = _FakeCallback(f"eltoq:{view_id}:refresh", user_id=9999, message=wait_msg)
        asyncio.run(cb_tasas(fake_app, cb_other))
        self.assertTrue(cb_other.answers[-1][1])


if __name__ == "__main__":
    unittest.main()
