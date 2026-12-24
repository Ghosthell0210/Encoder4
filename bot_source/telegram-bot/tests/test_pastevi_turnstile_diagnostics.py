"""Pruebas para diagnóstico claro y manejo mejorado de Turnstile en pastevi.com."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

_BOT_ROOT = Path(__file__).resolve().parent.parent
if str(_BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOT_ROOT))
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()

if importlib.util.find_spec("aiosqlite") is None:
    _aiosql_stub = types.ModuleType("aiosqlite")
    _aiosql_stub.Connection = object  # type: ignore[attr-defined]
    _aiosql_stub.Row = object  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = _aiosql_stub

from core import error_dossier  # noqa: E402
from core import pivigames  # noqa: E402


class _FakeXvfbProc:
    def __init__(self) -> None:
        self.terminated = False
        self.waited = False

    def poll(self):
        return None if not self.terminated else 0

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float = 3.0) -> int:
        self.waited = True
        return 0


class _FakeLocator:
    def __init__(self, on_click) -> None:
        self._on_click = on_click

    @property
    def first(self):
        return self

    async def count(self) -> int:
        return 1

    async def click(self, timeout: float = 5000) -> None:
        await self._on_click()


class _FakePage:
    def __init__(self, *, popup_gate: bool, reveal_after_submit: bool, token_len: int) -> None:
        self._popup_gate = popup_gate
        self._reveal_after_submit = reveal_after_submit
        self._token_len = token_len
        self.clicks = 0
        self.revealed = False
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True

    def set_default_timeout(self, _ms: int) -> None:
        return None

    async def goto(self, _url: str, **_kwargs) -> None:
        return None

    async def content(self) -> str:
        if self.revealed:
            return '<a href="https://www.mediafire.com/file/abc123/game.rar/file">MediaFire</a>'
        popup_attr = "https://ads.example/go" if self._popup_gate else ""
        return (
            f'<form method="post" data-continue-popup-url="{popup_attr}">'
            '<div class="cf-turnstile" data-sitekey="0x4AAAAAABuRojoPG6T5RyFE"></div>'
            '<button type="submit">Continuar</button></form>'
        )

    async def evaluate(self, script: str):
        if "dispatchEvent" in script:
            return None
        return {
            "hasPopupGate": self._popup_gate,
            "hasBtn": True,
            "disabled": False,
            "btnText": "Continuar",
            "hasToken": self._token_len > 5,
            "tokenLen": self._token_len,
            "iframeCount": 1,
        }

    def locator(self, _sel: str):
        async def _click() -> None:
            self.clicks += 1
            if self._reveal_after_submit:
                if self._popup_gate and self.clicks == 1:
                    return
                self.revealed = True

        return _FakeLocator(_click)


class _FakeBrowserEnv:
    def __init__(self, page: _FakePage) -> None:
        self.page = page
        self.launch_kwargs: dict = {}
        self.context_kwargs: dict = {}
        self.closed = False

    def build_playwright_module(self) -> types.ModuleType:
        env = self

        class _FakeContext:
            def __init__(self) -> None:
                self._page_listeners: list = []

            def on(self, ev: str, fn) -> None:
                if ev == "page":
                    self._page_listeners.append(fn)

            async def new_page(self):
                for listener in list(self._page_listeners):
                    listener(env.page)
                return env.page

        class _FakeBrowser:
            async def new_context(self, **kwargs):
                env.context_kwargs = dict(kwargs)
                return _FakeContext()

            async def close(self) -> None:
                env.closed = True

        class _FakeChromium:
            async def launch(self, **kwargs):
                env.launch_kwargs = dict(kwargs)
                return _FakeBrowser()

        class _FakeCM:
            async def __aenter__(self):
                return types.SimpleNamespace(chromium=_FakeChromium())

            async def __aexit__(self, *_exc):
                return False

        mod = types.ModuleType("patchright.async_api")
        mod.async_playwright = lambda: _FakeCM()  # type: ignore[attr-defined]
        return mod


class TestPasteviTurnstileDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        pivigames._PASTEVI_CACHE.clear()

    def test_missing_browser_reason_not_masked_as_antibot(self) -> None:
        async def _run() -> None:
            fake_sub = types.ModuleType("core.submanhwa")

            async def _ready(_b):
                return False, None

            fake_sub._ensure_patchright_ready_once = _ready  # type: ignore[attr-defined]
            fake_sub._select_browser_engine = lambda _b, _e, prefer_patchright=True: ("", None, False)  # type: ignore[attr-defined]
            fake_sub._start_ephemeral_xvfb = lambda _e: (None, "")  # type: ignore[attr-defined]

            async def _no_click(_p):
                return False

            fake_sub._try_click_cf_turnstile = _no_click  # type: ignore[attr-defined]

            with mock.patch.dict(sys.modules, {"core.submanhwa": fake_sub}):
                with mock.patch.object(pivigames, "_is_safe_public_http_url", return_value=True):
                    links, err = await pivigames.resolve_pastevi_links("https://pastevi.com/?v=kce")
            self.assertEqual(links, [])
            self.assertTrue(pivigames.is_local_browser_resolve_error(err))
            self.assertNotIn("anti-bot", err.lower())
            mapped = error_dossier.describe_user_error_sentence(err)
            self.assertNotEqual(
                mapped,
                "El servidor bloqueó el acceso temporalmente por protección anti-bot.",
            )

        asyncio.run(_run())

    def test_xvfb_headed_native_ua_and_popup_gate_resolution(self) -> None:
        async def _run() -> None:
            page = _FakePage(popup_gate=True, reveal_after_submit=True, token_len=120)
            browser_env = _FakeBrowserEnv(page)
            xvfb_proc = _FakeXvfbProc()
            fake_sub = types.ModuleType("core.submanhwa")

            async def _ready(_b):
                return True, Path("/usr/bin/chromium")

            fake_sub._ensure_patchright_ready_once = _ready  # type: ignore[attr-defined]
            fake_sub._select_browser_engine = lambda _b, _e, prefer_patchright=True: (  # type: ignore[attr-defined]
                "patchright",
                Path("/usr/bin/chromium"),
                True,
            )
            fake_sub._start_ephemeral_xvfb = lambda _e: (xvfb_proc, ":99")  # type: ignore[attr-defined]

            async def _no_click(_p):
                return False

            fake_sub._try_click_cf_turnstile = _no_click  # type: ignore[attr-defined]

            fake_pr_pkg = types.ModuleType("patchright")
            fake_pr_api = browser_env.build_playwright_module()
            with mock.patch.dict(
                sys.modules,
                {
                    "core.submanhwa": fake_sub,
                    "patchright": fake_pr_pkg,
                    "patchright.async_api": fake_pr_api,
                },
            ):
                with mock.patch.object(pivigames, "_is_safe_public_http_url", return_value=True):
                    links, err = await pivigames.resolve_pastevi_links(
                        "https://pastevi.com/?v=kce",
                        timeout_sec=10.0,
                    )
            self.assertEqual(err, "")
            self.assertEqual(links, ["https://www.mediafire.com/file/abc123/game.rar/file"])
            self.assertFalse(browser_env.launch_kwargs.get("headless"))
            self.assertEqual(browser_env.launch_kwargs.get("env", {}).get("DISPLAY"), ":99")
            self.assertNotIn(
                "--disable-blink-features=AutomationControlled",
                browser_env.launch_kwargs.get("args", []),
            )
            self.assertNotIn("user_agent", browser_env.context_kwargs)
            self.assertEqual(page.clicks, 2)
            self.assertFalse(page.closed)
            self.assertTrue(browser_env.closed)
            self.assertTrue(xvfb_proc.terminated)
            self.assertTrue(xvfb_proc.waited)

        asyncio.run(_run())

    def test_timeout_logs_masked_url_diagnostics_and_exact_turnstile_reason(self) -> None:
        async def _run() -> None:
            page = _FakePage(popup_gate=False, reveal_after_submit=False, token_len=0)
            browser_env = _FakeBrowserEnv(page)
            fake_sub = types.ModuleType("core.submanhwa")

            async def _ready(_b):
                return True, Path("/usr/bin/chromium")

            fake_sub._ensure_patchright_ready_once = _ready  # type: ignore[attr-defined]
            fake_sub._select_browser_engine = lambda _b, _e, prefer_patchright=True: (  # type: ignore[attr-defined]
                "patchright",
                Path("/usr/bin/chromium"),
                True,
            )
            fake_sub._start_ephemeral_xvfb = lambda _e: (None, "")  # type: ignore[attr-defined]

            async def _click_ok(_p):
                return True

            fake_sub._try_click_cf_turnstile = _click_ok  # type: ignore[attr-defined]
            fake_pr_pkg = types.ModuleType("patchright")
            fake_pr_api = browser_env.build_playwright_module()

            with mock.patch.dict(
                sys.modules,
                {
                    "core.submanhwa": fake_sub,
                    "patchright": fake_pr_pkg,
                    "patchright.async_api": fake_pr_api,
                },
            ):
                with mock.patch.object(pivigames, "_is_safe_public_http_url", return_value=True):
                    with self.assertLogs(pivigames.logger, level="WARNING") as cm:
                        links, err = await pivigames.resolve_pastevi_links(
                            "https://pastevi.com/?v=kce",
                            timeout_sec=1.5,
                        )
            self.assertEqual(links, [])
            self.assertIn("Cloudflare Turnstile no completó la verificación a tiempo", err)
            joined = "\n".join(cm.output)
            self.assertIn("[REDACTED]", joined)
            self.assertNotIn("v=kce", joined)
            self.assertIn("engine=patchright", joined)
            self.assertIn("mode=headless", joined)
            self.assertIn("iframes=1", joined)
            self.assertIn("clicks=1", joined)
            self.assertIn("token_len=0", joined)

        asyncio.run(_run())

    def test_blizzpaste_does_not_close_main_page_and_uses_xvfb_native_ua(self) -> None:
        from core import blizzboygames

        blizzboygames._BLIZZPASTE_CACHE.clear()

        async def _run() -> None:
            page = _FakePage(popup_gate=False, reveal_after_submit=True, token_len=120)
            browser_env = _FakeBrowserEnv(page)
            xvfb_proc = _FakeXvfbProc()
            fake_sub = types.ModuleType("core.submanhwa")

            async def _ready(_b):
                return True, Path("/usr/bin/chromium")

            fake_sub._ensure_patchright_ready_once = _ready  # type: ignore[attr-defined]
            fake_sub._select_browser_engine = lambda _b, _e, prefer_patchright=True: (  # type: ignore[attr-defined]
                "patchright",
                Path("/usr/bin/chromium"),
                True,
            )
            fake_sub._start_ephemeral_xvfb = lambda _e: (xvfb_proc, ":98")  # type: ignore[attr-defined]

            async def _no_click(_p):
                return False

            fake_sub._try_click_cf_turnstile = _no_click  # type: ignore[attr-defined]
            fake_pr_pkg = types.ModuleType("patchright")
            fake_pr_api = browser_env.build_playwright_module()

            with mock.patch.dict(
                sys.modules,
                {
                    "core.submanhwa": fake_sub,
                    "patchright": fake_pr_pkg,
                    "patchright.async_api": fake_pr_api,
                },
            ):
                with mock.patch.object(blizzboygames, "_is_safe_public_http_url", return_value=True):
                    links, err = await blizzboygames.resolve_blizzpaste_links(
                        "https://blizzpaste.com/test",
                        timeout_sec=10.0,
                    )
            self.assertEqual(err, "")
            self.assertEqual(links, ["https://www.mediafire.com/file/abc123/game.rar/file"])
            self.assertFalse(page.closed)
            self.assertFalse(browser_env.launch_kwargs.get("headless"))
            self.assertEqual(browser_env.launch_kwargs.get("env", {}).get("DISPLAY"), ":98")
            self.assertNotIn("user_agent", browser_env.context_kwargs)
            self.assertNotIn(
                "--disable-blink-features=AutomationControlled",
                browser_env.launch_kwargs.get("args", []),
            )
            self.assertTrue(xvfb_proc.terminated)
            self.assertTrue(xvfb_proc.waited)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
