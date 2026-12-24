"""Pruebas para core.http_utils (User-Agent, enmascarado de URLs y caché DNS anti-SSRF)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import socket
import sys
import types
import unittest
from unittest.mock import patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()
if importlib.util.find_spec("aiosqlite") is None:
    _aiosql_stub = types.ModuleType("aiosqlite")
    _aiosql_stub.Connection = object  # type: ignore[attr-defined]
    _aiosql_stub.Row = object  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = _aiosql_stub

from core import http_utils, juegosdepcfull, link_checker  # noqa: E402


class TestHttpUtils(unittest.TestCase):
    def setUp(self) -> None:
        http_utils.clear_dns_safety_cache()

    def tearDown(self) -> None:
        http_utils.clear_dns_safety_cache()

    def test_shared_defaults_and_aliases(self) -> None:
        self.assertIn("Chrome/134.0.0.0", http_utils.DEFAULT_USER_AGENT)
        self.assertEqual(link_checker._USER_AGENT, http_utils.DEFAULT_USER_AGENT)
        self.assertEqual(juegosdepcfull._USER_AGENT, http_utils.DEFAULT_USER_AGENT)
        self.assertIs(link_checker._mask_url_for_log, http_utils.mask_url_for_log)
        self.assertIs(juegosdepcfull._mask_url_for_log, http_utils.mask_url_for_log)

    def test_mask_url_for_log_hides_query_and_fragment(self) -> None:
        self.assertEqual(http_utils.mask_url_for_log(""), "")
        self.assertEqual(
            http_utils.mask_url_for_log("https://example.com/file?token=secret123#frag"),
            "https://example.com/file?[REDACTED]",
        )
        self.assertEqual(
            http_utils.mask_url_for_log("https://example.com/clean#section"),
            "https://example.com/clean",
        )
        self.assertEqual(
            http_utils.mask_url_for_log("not-a-url?pass=xyz"),
            "not-a-url",
        )

    def test_blocks_non_http_local_and_private_literal_ips(self) -> None:
        blocked = (
            "",
            "ftp://example.com/file.zip",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "http://localhost/admin",
            "http://localhost.localdomain/status",
            "http://printer.local/",
            "http://127.0.0.1/internal",
            "http://10.0.0.1/internal",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.10/",
            "http://[::1]/",
        )
        for url in blocked:
            with self.subTest(url=url):
                self.assertFalse(http_utils.is_safe_public_http_url(url))

        self.assertTrue(http_utils.is_safe_public_http_url("https://93.184.216.34/resource"))

    def test_dns_cache_reuses_resolved_verdict(self) -> None:
        fake_public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        fake_private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 0))]

        with patch.object(http_utils.socket, "getaddrinfo", return_value=fake_public) as mock_dns:
            self.assertTrue(http_utils.is_safe_public_http_url("https://cdn.example.com/a"))
            self.assertTrue(http_utils.is_safe_public_http_url("https://cdn.example.com/b"))
            self.assertEqual(mock_dns.call_count, 1)

        http_utils.clear_dns_safety_cache()
        with patch.object(http_utils.socket, "getaddrinfo", return_value=fake_private) as mock_dns:
            self.assertFalse(http_utils.is_safe_public_http_url("https://internal.example.com/a"))
            self.assertFalse(http_utils.is_safe_public_http_url("https://internal.example.com/b"))
            self.assertEqual(mock_dns.call_count, 1)

        http_utils.clear_dns_safety_cache()
        with patch.object(http_utils.socket, "getaddrinfo", return_value=[]) as mock_dns:
            self.assertFalse(http_utils.is_safe_public_http_url("https://empty.example.com/"))
            self.assertEqual(mock_dns.call_count, 1)

    def test_dns_error_is_not_cached_and_respects_fail_open(self) -> None:
        with patch.object(http_utils.socket, "getaddrinfo", side_effect=socket.gaierror("temp fail")) as mock_dns:
            self.assertFalse(http_utils.is_safe_public_http_url("https://flaky.example.com/", fail_open_on_dns_error=False))
            self.assertTrue(http_utils.is_safe_public_http_url("https://flaky.example.com/", fail_open_on_dns_error=True))
            self.assertEqual(mock_dns.call_count, 2)

        with patch.object(http_utils.socket, "getaddrinfo", side_effect=socket.gaierror("temp fail")):
            self.assertTrue(link_checker._is_safe_public_http_url("https://flaky.example.com/"))
            self.assertFalse(juegosdepcfull._is_safe_public_http_url("https://flaky.example.com/"))


if __name__ == "__main__":
    unittest.main()
