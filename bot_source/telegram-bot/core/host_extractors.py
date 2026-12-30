"""Extractores directos nativos para servidores de archivos populares.

Soporta MediaFire, Pixeldrain, GoFile, Buzzheavier, Google Drive, Dropbox,
Krakenfiles, 1Fichier, Qiwi y Bunkr usando curl-cffi (TLS Chrome) o aiohttp.
Mega se descarga con core/mega_dl.py (contenido cifrado, no es un enlace directo).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import html as html_lib
import json
import logging
import os
import re
import time
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import aiohttp

from core import net_guard
from core.error_classify import HostLinkError
from core.ffmpeg_bootstrap import has_curl_cffi

logger = logging.getLogger("hydrocompress.hosts")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(slots=True)
class ExtractedHostLink:
    host: str
    direct_url: str
    filename: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    size_bytes: int = 0
    item_id: str = ""
    rel_path: str = ""


@dataclass(slots=True)
class HostFolderItem:
    """Un archivo de una carpeta remota, listo para encolarse como trabajo independiente."""

    name: str
    size: int
    url: str
    rel_path: str = ""


@dataclass(slots=True)
class HostFolder:
    host: str
    title: str
    items: list[HostFolderItem] = field(default_factory=list)
    skipped: int = 0

    @property
    def total_size(self) -> int:
        return sum(i.size for i in self.items)


def identify_file_host(url: str) -> str | None:
    """Identifica si la URL pertenece a un servidor de archivos con extractor propio."""
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    mapping = {
        "gofile.io": "gofile",
        "pixeldrain.com": "pixeldrain",
        "pixeldrain.net": "pixeldrain",
        "pixeldrain.dev": "pixeldrain",
        "mediafire.com": "mediafire",
        "mfi.re": "mediafire",
        "buzzheavier.com": "buzzheavier",
        "bzzhr.co": "buzzheavier",
        "fuckingfast.net": "buzzheavier",
        "fuckingfast.co": "buzzheavier",
        "drive.google.com": "gdrive",
        "docs.google.com": "gdrive",
        "drive.usercontent.google.com": "gdrive",
        "dropbox.com": "dropbox",
        "dl.dropboxusercontent.com": "dropbox",
        "krakenfiles.com": "krakenfiles",
        "1fichier.com": "1fichier",
        "alterupload.com": "1fichier",
        "cjoint.net": "1fichier",
        "desfichiers.com": "1fichier",
        "dfichiers.com": "1fichier",
        "megadl.fr": "1fichier",
        "mesfichiers.org": "1fichier",
        "piecejointe.net": "1fichier",
        "pjointe.com": "1fichier",
        "tenvoi.com": "1fichier",
        "dl4free.com": "1fichier",
        "qiwi.gg": "qiwi",
        "spyderrock.com": "qiwi",
        "bunkr.si": "bunkr",
        "bunkr.cr": "bunkr",
        "bunkr.la": "bunkr",
        "bunkr.ru": "bunkr",
        "bunkr.ac": "bunkr",
        "bunkr.black": "bunkr",
        "bunkr.cat": "bunkr",
        "bunkr.media": "bunkr",
        "bunkr.red": "bunkr",
        "bunkr.site": "bunkr",
        "bunkr.ws": "bunkr",
        "bunkr.fi": "bunkr",
        "bunkr.sk": "bunkr",
        "bunkr.pk": "bunkr",
        "bunkr.is": "bunkr",
        "bunkr.to": "bunkr",
        "bunkr.ax": "bunkr",
        "bunkr.ci": "bunkr",
        "bunkr.ph": "bunkr",
        "bunkr.se": "bunkr",
        "bunkr.su": "bunkr",
        "bunkr.org": "bunkr",
        "bunkrr.su": "bunkr",
        "bunkrr.ru": "bunkr",
        "mega.nz": "mega",
        "mega.co.nz": "mega",
        "transfer.it": "transfer",
        "transfer.sh": "transfer",
        "videoapp.zip": "videoapp",
        "videoapp.to": "videoapp",
        "videoapp.cc": "videoapp",
        "megaup.net": "megaup",
        "megaup.to": "megaup",
        "vikingfile.com": "vikingfile",
        "vikingf1le.us.to": "vikingfile",
        "datanodes.to": "datanodes",
        "terabox.com": "terabox",
        "teraboxapp.com": "terabox",
        "terabox.app": "terabox",
        "terabox.club": "terabox",
        "terabox.fun": "terabox",
        "teraboxlink.com": "terabox",
        "1024tera.com": "terabox",
        "1024terabox.com": "terabox",
        "4funbox.com": "terabox",
        "mirrobox.com": "terabox",
        "nephobox.com": "terabox",
        "momerybox.com": "terabox",
        "tibibox.com": "terabox",
        "freeterabox.com": "terabox",
        "terasharelink.com": "terabox",
        "terafileshare.com": "terabox",
        "disk.yandex.com": "yandex",
        "disk.yandex.ru": "yandex",
        "yadi.sk": "yandex",
        "archive.org": "archive",
        "send.cm": "sendcm",
        "send.now": "sendcm",
        "workupload.com": "workupload",
        "modsfire.com": "modsfire",
        "akirabox.com": "akirabox",
        "akirabox.to": "akirabox",
        "ranoz.gg": "ranoz",
        "rootz.so": "rootz",
        "1cloudfile.com": "1cloudfile",
        "hexload.com": "hexload",
        "hexupload.net": "hexload",
        "usersdrive.com": "usersdrive",
        "uploady.io": "uploady",
        "desiupload.co": "desiupload",
        "bowfile.com": "bowfile",
        "sharemods.com": "sharemods",
        "uploadrar.com": "uploadrar",
        "dailyuploads.net": "dailyuploads",
        "drop.download": "dropdownload",
        "devuploads.com": "devuploads",
        "racaty.io": "racaty",
        "racaty.net": "racaty",
        "douploads.net": "douploads",
        "file-upload.net": "fileupload",
        "file-upload.com": "fileupload",
        "upfiles.com": "upfiles",
        "upfiles.io": "upfiles",
        "swisstransfer.com": "swisstransfer",
        "wetransfer.com": "wetransfer",
        "we.tl": "wetransfer",
        "filemail.com": "filemail",
        "files.fm": "filesfm",
        "fileditchfiles.me": "fileditch",
        "fileditchstuff.me": "fileditch",
        "fileditch.com": "fileditch",
        "fireload.com": "fireload",
        "sendspace.com": "sendspace",
        "filetransfer.io": "filetransfer",
        "fastupload.io": "fastupload",
        "ufile.io": "ufile",
        "uploadfiles.io": "ufile",
        "gigafile.nu": "gigafile",
        "onedrive.live.com": "onedrive",
        "1drv.ms": "onedrive",
        "uploadhaven.com": "uploadhaven",
        "catbox.moe": "catbox",
        "files.catbox.moe": "catbox",
        "litter.catbox.moe": "catbox",
        "litterbox.catbox.moe": "catbox",
        "0x0.st": "directbin",
        "uguu.se": "directbin",
        "pomf2.lain.la": "directbin",
        "files.vc": "directbin",
        "raw.githubusercontent.com": "directbin",
        "objects.githubusercontent.com": "directbin",
        "release-assets.githubusercontent.com": "directbin",
        "tmpfiles.org": "tmpfiles",
        "filebin.net": "filebin",
        "streamtape.com": "streamtape",
        "streamtape.to": "streamtape",
        "streamtape.net": "streamtape",
        "streamtape.xyz": "streamtape",
        "streamtape.site": "streamtape",
        "strtape.tech": "streamtape",
        "shavetape.cash": "streamtape",
        "mixdrop.co": "mixdrop",
        "mixdrop.ag": "mixdrop",
        "mixdrop.ps": "mixdrop",
        "mixdrop.si": "mixdrop",
        "mixdrop.sb": "mixdrop",
        "mixdrop.bz": "mixdrop",
        "mixdrop.vc": "mixdrop",
        "mixdrop.gl": "mixdrop",
        "mixdrop.ch": "mixdrop",
        "mixdrop.sx": "mixdrop",
        "mixdrop.my": "mixdrop",
        "mxdrop.to": "mixdrop",
        "voe.sx": "voe",
        "filemoon.sx": "filemoon",
        "filemoon.to": "filemoon",
        "filemoon.in": "filemoon",
        "filemoon.nl": "filemoon",
        "filemoon.wf": "filemoon",
        "doodstream.com": "doodstream",
        "dood.yt": "doodstream",
        "dood.to": "doodstream",
        "dood.so": "doodstream",
        "dood.la": "doodstream",
        "dood.ws": "doodstream",
        "dood.sh": "doodstream",
        "dood.watch": "doodstream",
        "ds2play.com": "doodstream",
        "doods.pro": "doodstream",
        "d000d.com": "doodstream",
        "d0000d.com": "doodstream",
        "streamwish.to": "streamwish",
        "streamwish.com": "streamwish",
        "strwish.com": "streamwish",
        "awish.pro": "streamwish",
        "swishsrv.com": "streamwish",
        "wishembed.pro": "streamwish",
        "vidhide.com": "vidhide",
        "vidhidepro.com": "vidhide",
        "vidhidevip.com": "vidhide",
        "vidoza.net": "vidoza",
        "videzz.net": "vidoza",
        "lulustream.com": "lulustream",
        "luluvdo.com": "lulustream",
    }
    path_low = (urlparse(url).path or "").lower()
    if host == "downloads.sourceforge.net" or (
        (host == "sourceforge.net" or host.endswith(".sourceforge.net"))
        and ("/files/" in path_low or path_low.endswith("/download"))
    ):
        return "sourceforge"
    if (host == "huggingface.co" or host.endswith(".huggingface.co")) and (
        "/resolve/" in path_low or "/blob/" in path_low
    ):
        return "huggingface"
    for domain, label in mapping.items():
        if host == domain or host.endswith(f".{domain}"):
            return label
    return None


_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = weakref.WeakKeyDictionary()
_SHARED_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()


def _is_real_aiohttp_client_session() -> bool:
    cls = getattr(aiohttp, "ClientSession", None)
    return bool(cls is not None and getattr(cls, "__module__", "").startswith("aiohttp"))


async def _get_shared_aiohttp_session() -> aiohttp.ClientSession | None:
    if not _is_real_aiohttp_client_session():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_AIOHTTP_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "closed", True):
        return sess
    connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300) if hasattr(aiohttp, "TCPConnector") else None
    sess_kw: dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=25)}
    if connector is not None:
        sess_kw["connector"] = connector
    sess = aiohttp.ClientSession(**sess_kw)
    _SHARED_AIOHTTP_SESSIONS[loop] = sess
    return sess


get_shared_aiohttp_session = _get_shared_aiohttp_session


async def _get_shared_curl_session() -> Any | None:
    if not has_curl_cffi():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_CURL_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "_closed", False):
        return sess
    from curl_cffi.requests import AsyncSession

    sess = AsyncSession(impersonate="chrome", timeout=25)
    _SHARED_CURL_SESSIONS[loop] = sess
    return sess


async def close_shared_host_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            with contextlib.suppress(Exception):
                await sess.close()
    for loop in list(_SHARED_CURL_SESSIONS.keys()):
        sess = _SHARED_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            with contextlib.suppress(Exception):
                await sess.close()


async def _http_get_text(url: str, headers: dict[str, str] | None = None) -> tuple[int, str, dict[str, str], str]:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    if "Cookie" not in hdrs and "cookie" not in hdrs:
        cookie_hdr = net_guard.get_cookies_for_url(url)
        if cookie_hdr:
            hdrs["Cookie"] = cookie_hdr
    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            sess = await _get_shared_curl_session()
            if sess is not None:
                req_kw: dict = {"headers": hdrs, "allow_redirects": True}
                if active_proxy:
                    req_kw["proxy"] = active_proxy
                resp = await sess.get(url, **req_kw)
                return resp.status_code, resp.text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)
        except Exception as exc:
            logger.debug("curl_cffi fallback a aiohttp en %s: %s", url[:60], exc)

    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    get_kw: dict = {"headers": hdrs, "allow_redirects": True}
    if aiohttp_proxy:
        get_kw["proxy"] = aiohttp_proxy
    shared_sess = await _get_shared_aiohttp_session()
    if shared_sess is not None:
        async with shared_sess.get(url, **get_kw) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
        async with sess.get(url, allow_redirects=True, **({"proxy": aiohttp_proxy} if aiohttp_proxy else {})) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)


async def _http_post_json(url: str, headers: dict[str, str] | None = None) -> dict:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    if "Cookie" not in hdrs and "cookie" not in hdrs:
        cookie_hdr = net_guard.get_cookies_for_url(url)
        if cookie_hdr:
            hdrs["Cookie"] = cookie_hdr
    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            sess = await _get_shared_curl_session()
            if sess is not None:
                req_kw: dict = {"headers": hdrs}
                if active_proxy:
                    req_kw["proxy"] = active_proxy
                resp = await sess.post(url, **req_kw)
                return json.loads(resp.text or "{}")
        except Exception as exc:
            logger.debug("curl_cffi POST fallback a aiohttp en %s: %s", url[:60], exc)

    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    post_kw: dict = {"headers": hdrs}
    if aiohttp_proxy:
        post_kw["proxy"] = aiohttp_proxy
    shared_sess = await _get_shared_aiohttp_session()
    if shared_sess is not None:
        async with shared_sess.post(url, **post_kw) as resp:
            return await resp.json(content_type=None)
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
        async with sess.post(url, **({"proxy": aiohttp_proxy} if aiohttp_proxy else {})) as resp:
            return await resp.json(content_type=None)


async def _http_post_form_text(
    url: str,
    data: dict[str, str],
    headers: dict[str, str] | None = None,
    *,
    allow_redirects: bool = False,
) -> tuple[int, str, dict[str, str], str]:
    hdrs = {"User-Agent": _UA, **(headers or {})}
    if "Cookie" not in hdrs and "cookie" not in hdrs:
        cookie_hdr = net_guard.get_cookies_for_url(url)
        if cookie_hdr:
            hdrs["Cookie"] = cookie_hdr
    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            sess = await _get_shared_curl_session()
            if sess is not None:
                req_kw: dict = {"headers": hdrs, "data": data, "allow_redirects": allow_redirects}
                if active_proxy:
                    req_kw["proxy"] = active_proxy
                resp = await sess.post(url, **req_kw)
                return resp.status_code, resp.text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)
        except Exception as exc:
            logger.debug("curl_cffi POST form fallback a aiohttp en %s: %s", url[:60], exc)

    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    post_kw: dict = {"headers": hdrs, "data": data, "allow_redirects": allow_redirects}
    if aiohttp_proxy:
        post_kw["proxy"] = aiohttp_proxy
    shared_sess = await _get_shared_aiohttp_session()
    if shared_sess is not None:
        async with shared_sess.post(url, **post_kw) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
        async with sess.post(url, data=data, allow_redirects=allow_redirects, **({"proxy": aiohttp_proxy} if aiohttp_proxy else {})) as resp:
            text = await resp.text(errors="replace")
            return resp.status, text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)


def _filename_from_content_disposition(disp: str) -> str:
    if not disp:
        return ""
    m_utf = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)", disp)
    if m_utf:
        return unquote(m_utf.group(1)).strip().strip("\"'")
    m_std = re.search(r'filename\s*=\s*"?([^";\r\n]+)"?', disp, re.IGNORECASE)
    if m_std:
        return unquote(m_std.group(1)).strip().strip("\"'")
    return ""


async def _probe_direct_binary(
    url: str,
    headers: dict[str, str] | None = None,
) -> tuple[bool, int, str, int, str]:
    """Comprueba con HEAD / Range si una URL responde con binario directo sin leer el cuerpo completo."""
    hdrs = {"User-Agent": _UA, **(headers or {})}
    if "Cookie" not in hdrs and "cookie" not in hdrs:
        cookie_hdr = net_guard.get_cookies_for_url(url)
        if cookie_hdr:
            hdrs["Cookie"] = cookie_hdr
    active_proxy = net_guard.get_active_proxy(url)
    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )

    def _eval_headers(status_code: int, rh: dict[str, str], final_u: str) -> tuple[bool, int, str, int, str]:
        ctype = (rh.get("content-type") or "").lower()
        disp = rh.get("content-disposition") or ""
        fname = _filename_from_content_disposition(disp)
        size_val = 0
        crange = rh.get("content-range") or ""
        m_cr = re.search(r"/(\d+)\s*$", crange)
        if m_cr:
            size_val = int(m_cr.group(1))
        elif (rh.get("content-length") or "").isdigit():
            size_val = int(rh["content-length"])
        is_html = "text/html" in ctype or "application/xhtml" in ctype
        ok_bin = status_code in (200, 206) and not is_html and ("attachment" in disp.lower() or "application/" in ctype or "video/" in ctype or "audio/" in ctype or size_val > 65536)
        return ok_bin, status_code, final_u, size_val, fname

    if has_curl_cffi():
        try:
            sess = await _get_shared_curl_session()
            if sess is not None:
                req_kw: dict[str, Any] = {"headers": {**hdrs, "Range": "bytes=0-0"}, "allow_redirects": True}
                if active_proxy:
                    req_kw["proxy"] = active_proxy
                resp = await sess.get(url, **req_kw)
                rh = {k.lower(): v for k, v in resp.headers.items()}
                return _eval_headers(int(resp.status_code), rh, str(resp.url))
        except Exception as exc:
            logger.debug("curl_cffi probe fallback a aiohttp en %s: %s", url[:60], exc)

    try:
        req_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
        if aiohttp_proxy:
            req_kw["proxy"] = aiohttp_proxy
        shared_sess = await _get_shared_aiohttp_session()
        if shared_sess is not None:
            async with shared_sess.head(url, **req_kw) as resp:
                rh = {k.lower(): v for k, v in resp.headers.items()}
                ok_b, sc, fu, sz, fn = _eval_headers(int(resp.status), rh, str(resp.url))
                if ok_b or sc in (403, 404, 410):
                    return ok_b, sc, fu, sz, fn
            range_hdrs = {**hdrs, "Range": "bytes=0-0"}
            async with shared_sess.get(url, headers=range_hdrs, **{k: v for k, v in req_kw.items() if k != "headers"}) as resp:
                rh = {k.lower(): v for k, v in resp.headers.items()}
                return _eval_headers(int(resp.status), rh, str(resp.url))
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            raw_kw = {"allow_redirects": True}
            if aiohttp_proxy:
                raw_kw["proxy"] = aiohttp_proxy
            async with sess.head(url, **raw_kw) as resp:
                rh = {k.lower(): v for k, v in resp.headers.items()}
                ok_b, sc, fu, sz, fn = _eval_headers(int(resp.status), rh, str(resp.url))
                if ok_b or sc in (403, 404, 410):
                    return ok_b, sc, fu, sz, fn
            async with sess.get(url, headers={"Range": "bytes=0-0"}, **raw_kw) as resp:
                rh = {k.lower(): v for k, v in resp.headers.items()}
                return _eval_headers(int(resp.status), rh, str(resp.url))
    except Exception as exc:
        logger.debug("Probe directo falló en %s: %s", url[:60], exc)
        return False, 0, url, 0, ""


def _parse_mediafire_target(url: str) -> tuple[str, str, str, str]:
    """Clasifica una URL de MediaFire en (kind, key, hint_name, canonical_page_url)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host == "mfi.re" or host.endswith(".mfi.re"):
        return "short", "", "", url

    if re.match(r"^download\d*\.mediafire\.com$", host):
        m_dl = re.match(r"^/[^/]+/([A-Za-z0-9]{10,24})(?:/([^/?#]+))?", path)
        if m_dl:
            qk = m_dl.group(1)
            raw_fn = unquote(m_dl.group(2) or "").strip()
            canon = (
                f"https://www.mediafire.com/file/{qk}/{quote(raw_fn, safe='._+-()[]')}/file"
                if raw_fn
                else f"https://www.mediafire.com/file/{qk}/file"
            )
            return "direct_cdn", qk, raw_fn, canon
        raw_fn = unquote(path.rstrip("/").rsplit("/", 1)[-1]).strip()
        return "direct_cdn", "", raw_fn, ""

    m_fold = re.search(r"/folder/([A-Za-z0-9]{8,24})", path, re.IGNORECASE)
    if m_fold:
        return "folder", m_fold.group(1), "", url

    m_file = re.search(
        r"/(?:file_premium|file|view|download)/([A-Za-z0-9]{8,24})(?:/([^/?#]+))?",
        path,
        re.IGNORECASE,
    )
    if m_file:
        qk = m_file.group(1)
        raw_fn = unquote(m_file.group(2) or "").strip()
        if raw_fn.lower() == "file":
            raw_fn = ""
        canon = (
            f"https://www.mediafire.com/file/{qk}/{quote(raw_fn, safe='._+-()[]')}/file"
            if raw_fn
            else f"https://www.mediafire.com/file/{qk}/file"
        )
        return "file", qk, raw_fn, canon

    m_q = re.match(r"^\??([A-Za-z0-9]{10,24})(?:$|&)", parsed.query or "")
    if m_q:
        qk = m_q.group(1)
        return "file", qk, "", f"https://www.mediafire.com/file/{qk}/file"

    return "file", "", "", url


async def _fetch_mediafire_file_info(quickkey: str) -> dict[str, Any] | None:
    """Consulta metadatos públicos de MediaFire (filename, tamaño, privacidad) sin exponer errores transitorios."""
    if not quickkey:
        return None
    api_url = f"https://www.mediafire.com/api/1.5/file/get_info.php?quick_key={quote(quickkey)}&response_format=json"
    try:
        st, txt, _, _ = await _http_get_text(api_url)
    except Exception:
        return None
    try:
        payload = json.loads(txt or "{}")
    except ValueError:
        payload = {}
    resp_obj = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(resp_obj, dict):
        if st in (404, 410):
            return {"_not_found": True, "_short_key": len(quickkey) < 13}
        return None
    if str(resp_obj.get("result") or "") == "Error":
        err_code = int(resp_obj.get("error") or 0)
        msg_l = str(resp_obj.get("message") or "").lower()
        if err_code in (110, 111, 112) or "unknown or invalid quickkey" in msg_l or st in (404, 410):
            return {"_not_found": True, "_short_key": len(quickkey) < 13}
        return None
    finfo = resp_obj.get("file_info")
    if not isinstance(finfo, dict):
        return None
    links = finfo.get("links") if isinstance(finfo.get("links"), dict) else {}
    return {
        "quickkey": str(finfo.get("quickkey") or quickkey),
        "filename": str(finfo.get("filename") or "").strip(),
        "size_bytes": int(finfo.get("size") or 0) if str(finfo.get("size") or "").isdigit() else 0,
        "password_protected": str(finfo.get("password_protected") or "no").lower() == "yes",
        "privacy": str(finfo.get("privacy") or "public").lower(),
        "normal_download": str(links.get("normal_download") or "").strip(),
    }


async def _extract_mediafire(url: str) -> ExtractedHostLink:
    kind, quickkey, hint_name, canonical_url = _parse_mediafire_target(url)
    if kind == "folder":
        raise HostLinkError("MediaFire: el enlace apunta a una carpeta; usa la expansión de carpetas para listar los archivos.")

    if kind == "direct_cdn":
        ok_bin, cdn_status, cdn_final, cdn_size, cdn_fname = await _probe_direct_binary(url)
        if ok_bin:
            fname = cdn_fname or hint_name or unquote(urlparse(cdn_final).path.rsplit("/", 1)[-1]) or "mediafire_file"
            return ExtractedHostLink(
                host="mediafire",
                direct_url=cdn_final,
                filename=fname,
                size_bytes=cdn_size,
                headers={"Referer": "https://www.mediafire.com/"},
            )
        if not canonical_url:
            raise HostLinkError(f"MediaFire: enlace directo inválido o expirado (HTTP {cdn_status or 403}).")
        logger.info(
            "MediaFire CDN directo (%s) respondió HTTP %s (IP/sesión caducada); regenerando desde %s",
            urlparse(url).hostname,
            cdn_status,
            canonical_url,
        )
        page_url = canonical_url
    else:
        page_url = canonical_url or url

    api_info = await _fetch_mediafire_file_info(quickkey) if quickkey else None
    if isinstance(api_info, dict) and api_info.get("_not_found"):
        if api_info.get("_short_key"):
            raise HostLinkError(
                "MediaFire: clave de archivo incompleta o no encontrada (404). Verifica que no falten caracteres al final del enlace."
            )
        raise HostLinkError("MediaFire: el archivo fue eliminado o no existe (404).")
    if isinstance(api_info, dict) and api_info.get("password_protected"):
        raise HostLinkError("MediaFire: el archivo está protegido con contraseña.")

    browser_target = (
        str(api_info.get("normal_download") or "") if isinstance(api_info, dict) else ""
    ) or page_url
    if isinstance(api_info, dict) and api_info.get("normal_download") and kind == "direct_cdn":
        page_url = str(api_info["normal_download"])

    status, html, _, final_url = await _http_get_text(page_url)
    low = (html or "").lower()
    if status in (404, 410):
        if quickkey and len(quickkey) < 13:
            raise HostLinkError(
                "MediaFire: el archivo no existe o el enlace está incompleto (HTTP 404). Revisa la URL completa."
            )
        raise HostLinkError("MediaFire: el archivo fue eliminado o no existe (HTTP 404).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(
            f"MediaFire devolvió HTTP {status}; intentando descarga con Chromium.",
            target_url=browser_target,
        )
    if ("just a moment" in low and "cf-browser-verification" in low) or "enable javascript and cookies" in low:
        raise BrowserDownloadRequiredError(
            "MediaFire bloqueó la petición con desafío Cloudflare; intentando con Chromium.",
            target_url=browser_target,
        )
    if "file removed" in low or "something appears to be missing" in low or "invalid or deleted file" in low:
        raise HostLinkError("MediaFire: el archivo fue eliminado o no existe (404).")

    direct = ""
    # 1) Botón principal de descarga (independiente del orden de atributos)
    for m_btn in re.finditer(r"<a\b([^>]+)>", html, re.IGNORECASE):
        attrs = m_btn.group(1)
        if 'id="downloadButton"' in attrs or 'aria-label="Download file"' in attrs or "download_link" in attrs:
            m_scr = re.search(r'data-scrambled-url="([^"]+)"', attrs, re.IGNORECASE)
            if m_scr:
                with contextlib.suppress(Exception):
                    decoded = base64.b64decode(m_scr.group(1)).decode("utf-8", errors="ignore").strip()
                    if decoded.startswith(("http://", "https://")):
                        direct = decoded
                        break
            m_href = re.search(r'href="(https?://[^"]+)"', attrs, re.IGNORECASE)
            if m_href and "mediafire.com/file" not in m_href.group(1).lower():
                direct = html_lib.unescape(m_href.group(1))
                break

    # 2) Patrón directo de servidores downloadXXXX.mediafire.com
    if not direct:
        m = re.search(r'href="(https?://download\d+\.mediafire\.com/[^"]+)"', html, re.IGNORECASE)
        if m:
            direct = html_lib.unescape(m.group(1))
    if not direct:
        m_scr = re.search(r'data-scrambled-url="([A-Za-z0-9+/=]{16,})"', html)
        if m_scr:
            with contextlib.suppress(Exception):
                decoded = base64.b64decode(m_scr.group(1)).decode("utf-8", errors="ignore").strip()
                if decoded.startswith(("http://", "https://")):
                    direct = decoded
    if not direct:
        m_js = re.search(r'window\.location\.href\s*=\s*["\'](https?://download\d*\.mediafire\.com/[^"\']+)["\']', html, re.IGNORECASE)
        if m_js:
            direct = html_lib.unescape(m_js.group(1))

    if not direct:
        raise BrowserDownloadRequiredError(
            "MediaFire no mostró el botón directo en HTML; intentando con Chromium.",
            target_url=browser_target,
        )
    api_fname = str((api_info or {}).get("filename") or "").strip() if isinstance(api_info, dict) else ""
    api_size = int((api_info or {}).get("size_bytes") or 0) if isinstance(api_info, dict) else 0
    fname = api_fname or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or hint_name or "mediafire_file"
    return ExtractedHostLink(
        host="mediafire",
        direct_url=direct,
        filename=fname,
        size_bytes=api_size,
        headers={"Referer": final_url},
    )


async def _extract_pixeldrain(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    m = re.search(r"/(?:u|l)/([A-Za-z0-9]+)", parsed.path)
    if not m:
        raise RuntimeError("URL de Pixeldrain no válida.")
    file_id = m.group(1)
    if "/l/" in (parsed.path or "").lower():
        _, list_txt, _, _ = await _http_get_text(f"https://pixeldrain.com/api/list/{file_id}")
        try:
            ldata = json.loads(list_txt or "{}")
        except ValueError:
            ldata = {}
        files = ldata.get("files") if isinstance(ldata, dict) else None
        if isinstance(files, list) and files:
            chosen = max(files, key=lambda f: int((f or {}).get("size") or 0))
            cid = str(chosen.get("id") or file_id)
            return ExtractedHostLink(
                host="pixeldrain",
                direct_url=f"https://pixeldrain.com/api/file/{cid}?download",
                filename=str(chosen.get("name") or f"pixeldrain_{cid}"),
                size_bytes=int(chosen.get("size") or 0),
            )
    direct = f"https://pixeldrain.com/api/file/{file_id}?download"
    fname = f"pixeldrain_{file_id}"
    try:
        _, info_txt, _, _ = await _http_get_text(f"https://pixeldrain.com/api/file/{file_id}/info")
        data = json.loads(info_txt)
        if data.get("name"):
            fname = str(data["name"])
        size = int(data.get("size") or 0)
    except Exception:
        size = 0
    return ExtractedHostLink(host="pixeldrain", direct_url=direct, filename=fname, size_bytes=size)


class GofileError(HostLinkError):
    """Fallo controlado al resolver un enlace de GoFile."""


class BrowserDownloadRequiredError(HostLinkError):
    """El host requiere navegador Chromium (temporizador JS / SPA) para iniciar la descarga."""

    def __init__(self, message: str, *, target_url: str = "") -> None:
        super().__init__(message)
        self.target_url = target_url


class GofileSaltError(GofileError):
    """Ninguna sal conocida produce un X-Website-Token válido (GoFile la rotó)."""


_GOFILE_API = "https://api.gofile.io"
_GOFILE_LANG = "en-US"
# Token web estático histórico (dist/js/config.js); hoy suele ser un señuelo, se prueba el último.
_GOFILE_STATIC_WT = "4fd6sg89d7s6"
# Sales conocidas del token web (wt.obf.js). GoFile las rota: se prueban en orden y se recuerda la
# que funcione. Se puede fijar una nueva sin tocar el código con GOFILE_WT_SALT="salA,salB".
_GOFILE_DEFAULT_SALTS = ("12af056dacea0b", "gf2026x", "9844d94d963d30")
_GOFILE_TOKEN_TTL_SEC = 6 * 3600
_GOFILE_LISTING_TTL_SEC = 90
_GOFILE_SALT_COOLDOWN_SEC = 600
_GOFILE_MAX_FOLDER_CALLS = 15
_GOFILE_MAX_DEPTH = 4


class _GofileState:
    """Estado compartido: el token de invitado debe ser el mismo en el listado y en la descarga."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.token = ""
        self.token_ts = 0.0
        self.good_salt = ""
        self.dead_until = 0.0
        self.listings: dict[str, tuple[float, str, list[ExtractedHostLink]]] = {}


_gofile = _GofileState()


def reset_gofile_state() -> None:
    _gofile.reset()


def invalidate_gofile_cache(url_or_id: str = "") -> None:
    """Invalida sesión y listado cacheado de GoFile para forzar nueva autorización en /contents."""
    target = (url_or_id or "").strip()
    m = re.search(r"/d/([A-Za-z0-9_-]+)", target)
    if m:
        _gofile.listings.pop(m.group(1), None)
    elif target and re.fullmatch(r"[A-Za-z0-9_-]+", target):
        _gofile.listings.pop(target, None)
    else:
        _gofile.listings.clear()
    _gofile.token = ""
    _gofile.token_ts = 0.0


def gofile_website_token(account_token: str, salt: str, now: float | None = None) -> str:
    """X-Website-Token = sha256(UA::idioma::accountToken::ventana_4h::sal)."""
    slot = int((time.time() if now is None else now) // 14400)
    raw = f"{_UA}::{_GOFILE_LANG}::{account_token}::{slot}::{salt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _gofile_salts() -> list[str]:
    env = [s.strip() for s in os.getenv("GOFILE_WT_SALT", "").split(",") if s.strip()]
    ordered = [*env, *([_gofile.good_salt] if _gofile.good_salt else []), *_GOFILE_DEFAULT_SALTS]
    return list(dict.fromkeys(ordered))


def _gofile_base_headers(account_token: str = "") -> dict[str, str]:
    hdrs = {"X-BL": _GOFILE_LANG, "Origin": "https://gofile.io", "Referer": "https://gofile.io/"}
    if account_token:
        hdrs["Authorization"] = f"Bearer {account_token}"
    return hdrs


def _gofile_download_headers(token: str) -> dict[str, str]:
    return {
        "Cookie": f"accountToken={token}",
        "User-Agent": _UA,
        "Referer": "https://gofile.io/",
        "Origin": "https://gofile.io",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
    }


async def _get_gofile_token(force_new: bool = False) -> str:
    """Token de invitado (o GOFILE_TOKEN del usuario); se cachea y se reutiliza entre llamadas."""
    env_tok = os.getenv("GOFILE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if not force_new and _gofile.token and (time.time() - _gofile.token_ts) < _GOFILE_TOKEN_TTL_SEC:
        return _gofile.token

    last = ""
    for salt in (*_gofile_salts(), ""):
        hdrs = _gofile_base_headers()
        if salt:
            hdrs["X-Website-Token"] = gofile_website_token("", salt)
        try:
            acc = await _http_post_json(f"{_GOFILE_API}/accounts", headers=hdrs)
        except Exception as exc:  # noqa: BLE001
            last = str(exc)[:80] or type(exc).__name__
            continue
        data = acc.get("data") if isinstance(acc, dict) else None
        token = str((data or {}).get("token") or "") if isinstance(data, dict) else ""
        if token:
            _gofile.token, _gofile.token_ts = token, time.time()
            return token
        last = str((acc or {}).get("status") or "sin token") if isinstance(acc, dict) else "respuesta inválida"
        if "ratelimit" in last.lower():
            await asyncio.sleep(2.0)
    raise GofileError(f"No se pudo crear la sesión de invitado en GoFile ({last}).")


async def _gofile_contents_api(content_id: str, token: str, password: str = "") -> dict:
    """GET /contents/<id> firmando con el token web calculado; prueba sales y recuerda la válida.

    Si todas las sales fallan se renueva el token de invitado una vez (puede haber caducado) y se
    reintenta con la mejor sal; solo entonces se declara la sal obsoleta y se entra en cooldown
    (varios 401 seguidos pueden acabar en un baneo temporal de la IP).
    """
    if _gofile.dead_until > time.time():
        raise GofileSaltError("Las sales conocidas de GoFile no funcionan (en cooldown).")
    query = "contentFilter=&page=1&pageSize=1000&sortField=name&sortDirection=1"
    if password:
        query += "&password=" + hashlib.sha256(password.encode("utf-8")).hexdigest()
    url = f"{_GOFILE_API}/contents/{content_id}?{query}"

    async def _one(salt: str, tok: str) -> tuple[int, str, dict]:
        """Una petición (con reintentos por rate limit) -> (código HTTP, status de GoFile, payload)."""
        code, status_name, payload = 0, "", {}
        for rl_try in range(3):
            hdrs = _gofile_base_headers(tok)
            hdrs["X-Website-Token"] = gofile_website_token(tok, salt) if salt else _GOFILE_STATIC_WT
            code, text, _, _ = await _http_get_text(url, hdrs)
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            status_name = str(payload.get("status") or "")
            if status_name == "error-rateLimit" or code == 429:
                await asyncio.sleep(2.0 * (rl_try + 1))
                continue
            break
        return code, status_name, payload

    def _check_terminal(code: int, status_name: str) -> None:
        if status_name in {"error-passwordRequired", "error-passwordWrong"}:
            raise GofileError("La carpeta de GoFile está protegida con contraseña (no soportado).")
        if status_name == "error-notFound":
            raise GofileError("El enlace de GoFile no existe o fue eliminado.")
        if status_name == "error-rateLimit" or code == 429:
            raise GofileError("GoFile limitó las peticiones (rate limit); reintenta en unos minutos.")

    salts = [*_gofile_salts(), ""]
    for round_idx in range(2):
        candidates = salts if round_idx == 0 else salts[:1]
        for salt in candidates:
            code, status_name, payload = await _one(salt, token)
            if status_name == "ok":
                if salt:
                    _gofile.good_salt = salt
                data = payload.get("data")
                return data if isinstance(data, dict) else {}
            _check_terminal(code, status_name)
            if status_name == "error-notPremium" or code == 401:
                continue  # sal o sesión incorrectas: probar la siguiente
            raise GofileError(f"GoFile devolvió «{status_name or f'HTTP {code}'}».")
        if round_idx == 0 and not os.getenv("GOFILE_TOKEN", "").strip():
            token = await _get_gofile_token(force_new=True)  # la sesión de invitado pudo caducar
    _gofile.dead_until = time.time() + _GOFILE_SALT_COOLDOWN_SEC
    raise GofileSaltError("GoFile rechazó el token web con todas las sales conocidas.")


def _gofile_items_from_children(
    content_id: str, data: dict, token: str, prefix: str, out: list[ExtractedHostLink]
) -> list[tuple[str, str]]:
    """Añade los archivos de `data` a `out`; devuelve las subcarpetas [(id, ruta)] pendientes."""
    subfolders: list[tuple[str, str]] = []
    if not isinstance(data, dict):
        return subfolders

    if data.get("type") == "file" and data.get("link"):
        link = str(data.get("link") or "")
        name = str(data.get("name") or "gofile_file")
        if link:
            out.append(
                ExtractedHostLink(
                    host="gofile",
                    direct_url=link,
                    filename=name,
                    headers=_gofile_download_headers(token),
                    size_bytes=int(data.get("size") or 0),
                    item_id=str(data.get("id") or content_id),
                    rel_path=f"{prefix}{name}",
                )
            )
        return subfolders

    children = data.get("children") or {}
    child_iter = children.values() if isinstance(children, dict) else (children if isinstance(children, list) else [])
    for child in child_iter:
        if not isinstance(child, dict):
            continue
        name = str(child.get("name") or "gofile_file")
        if child.get("type") == "folder":
            if child.get("id"):
                subfolders.append((str(child["id"]), f"{prefix}{name}/"))
            continue
        link = str(child.get("link") or "")
        if not link:
            continue
        out.append(
            ExtractedHostLink(
                host="gofile",
                direct_url=link,
                filename=name,
                headers=_gofile_download_headers(token),
                size_bytes=int(child.get("size") or 0),
                item_id=str(child.get("id") or ""),
                rel_path=f"{prefix}{name}",
            )
        )
    return subfolders


async def _gofile_list(content_id: str) -> tuple[str, list[ExtractedHostLink]]:
    """Lista todos los archivos (recursivo) de un contenido de GoFile con caché de corta duración."""
    cached = _gofile.listings.get(content_id)
    if cached and (time.time() - cached[0]) < _GOFILE_LISTING_TTL_SEC:
        cached_items = list(cached[2])
        if not _gofile.token or not cached_items or cached_items[0].headers.get("Cookie") == f"accountToken={_gofile.token}":
            return cached[1], cached_items

    out: list[ExtractedHostLink] = []
    try:
        token = await _get_gofile_token()
        top = await _gofile_contents_api(content_id, token)
    except GofileError as gf_err:
        low_gf = str(gf_err).lower()
        is_terminal_missing = (
            "contraseña" in low_gf
            or "no existe" in low_gf
            or "eliminado" in low_gf
        )
        if not isinstance(gf_err, GofileSaltError) and is_terminal_missing:
            raise
        logger.warning(
            "GoFile API fallback a Chromium para %s (%s).",
            content_id,
            str(gf_err)[:80],
        )
        from core.gofile_browser import fetch_gofile_contents_via_browser

        top, token = await fetch_gofile_contents_via_browser(
            content_id, Path(__file__).resolve().parent.parent / "bin"
        )
        _gofile.token, _gofile.token_ts = token, time.time()
        _gofile_items_from_children(content_id, top, token, "", out)
    else:
        pending = _gofile_items_from_children(content_id, top, token, "", out)
        calls = 0
        depth = 0
        while pending and calls < _GOFILE_MAX_FOLDER_CALLS and depth < _GOFILE_MAX_DEPTH:
            depth += 1
            nxt: list[tuple[str, str]] = []
            for sub_id, prefix in pending:
                if calls >= _GOFILE_MAX_FOLDER_CALLS:
                    break
                calls += 1
                sub = await _gofile_contents_api(sub_id, token)
                nxt.extend(_gofile_items_from_children(sub_id, sub, token, prefix, out))
            pending = nxt

    if not out:
        raise GofileError("La carpeta de GoFile está vacía o protegida.")
    title = str(top.get("name") or content_id)
    _gofile.listings[content_id] = (time.time(), title, list(out))
    return title, out


def _pick_primary_gofile_item(items: list[ExtractedHostLink]) -> ExtractedHostLink:
    if len(items) <= 1:
        return items[0]
    vid_exts = (".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts")
    arc_exts = (".rar", ".zip", ".7z")
    junk_exts = (".nfo", ".txt", ".srt", ".ass", ".vtt", ".jpg", ".jpeg", ".png", ".url", ".md5", ".sfv")

    def _score(it: ExtractedHostLink) -> tuple[int, int, int]:
        name_l = (it.filename or "").lower()
        is_sample = "sample" in name_l or "trailer" in name_l or "muestra" in name_l
        if name_l.endswith(vid_exts) and not is_sample:
            tier = 4
        elif re.search(r"(?:part0*1\.rar|\.001$)", name_l) or (name_l.endswith(arc_exts) and not re.search(r"part0*[2-9]|part\d{2,}|\.\d{3}$", name_l)):
            tier = 3
        elif name_l.endswith(vid_exts):
            tier = 2
        elif not name_l.endswith(junk_exts):
            tier = 1
        else:
            tier = 0
        return (tier, int(it.size_bytes or 0), -len(name_l))

    return max(items, key=_score)


async def _extract_gofile(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    path = parsed.path or ""

    # 1) Enlace directo CDN de GoFile (ej. https://store1.gofile.io/download/web/<uuid>/<archivo>)
    if re.search(r"/download/(?:web/|direct/)?[A-Za-z0-9_-]+/.+", path):
        token = await _get_gofile_token()
        raw_name = unquote(path.rstrip("/").rsplit("/", 1)[-1]).strip() or "gofile_file"
        return ExtractedHostLink(
            host="gofile",
            direct_url=url,
            filename=raw_name,
            headers=_gofile_download_headers(token),
        )

    # 2) Enlace estándar de carpeta/contenido (https://gofile.io/d/<content_id>[#<id_archivo>])
    m = re.search(r"/d/([A-Za-z0-9_-]+)", path)
    if not m:
        raise GofileError("URL de GoFile no válida.")
    content_id = m.group(1)
    _, items = await _gofile_list(content_id)

    wanted = unquote(parsed.fragment or "").strip()
    if wanted:
        for it in items:
            if it.item_id == wanted:
                return it
        raise GofileError("El archivo indicado ya no está en la carpeta de GoFile.")
    if len(items) > 1:
        picked = _pick_primary_gofile_item(items)
        logger.warning("GoFile %s contiene %d archivos; seleccionado principal '%s'.", content_id, len(items), picked.filename)
        return picked
    return items[0]


async def _extract_buzzheavier(url: str) -> ExtractedHostLink:
    clean = url.rstrip("/")
    dl_endpoint = clean if clean.endswith("/download") else f"{clean}/download"
    status, html, hdrs, final_url = await _http_get_text(dl_endpoint, headers={"Referer": clean, "HX-Request": "true"})
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"Buzzheavier devolvió HTTP {status}; intentando descarga con Chromium.")
    if status >= 400:
        raise HostLinkError(f"Buzzheavier devolvió HTTP {status}.")
    low = (html or "").lower()
    if "file not found" in low or "has been removed" in low or "not found" in low[:500]:
        raise HostLinkError("Buzzheavier: el archivo no existe o fue eliminado (404).")
    hx_redirect = hdrs.get("hx-redirect") or hdrs.get("location")
    if hx_redirect:
        direct = urljoin(final_url, hx_redirect)
        fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "buzzheavier_video.mp4"
        return ExtractedHostLink(host="buzzheavier", direct_url=direct, filename=fname, headers={"Referer": clean})
    for pat in (
        r'href="(https?://[^"]+/(?:dl|d)/[^"]+)"',
        r'window\.open\(\s*["\'](https?://[^"\']+/(?:dl|d)/[^"\']+)["\']',
        r'(https?://(?:[a-z0-9-]+\.)?(?:buzzheavier\.com|bzzhr\.co|fuckingfast\.(?:net|co)|ts\.buzzheavier\.com|ts\.bzzhr\.co|ts\.fuckingfast\.net)/(?:dl|d)/[^"\'\s<>]+)',
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            direct = html_lib.unescape(m.group(1))
            fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "buzzheavier_video.mp4"
            return ExtractedHostLink(host="buzzheavier", direct_url=direct, filename=fname, headers={"Referer": clean})
    raise BrowserDownloadRequiredError("Buzzheavier requiere navegador Chromium para obtener el enlace directo.")


async def _extract_gdrive(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    file_id = ""
    m = re.search(r"/file/d/([A-Za-z0-9_-]+)", parsed.path)
    if m:
        file_id = m.group(1)
    else:
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"]:
            file_id = qs["id"][0]
    if not file_id:
        raise RuntimeError("No se encontró el ID del archivo en Google Drive.")
    direct = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    return ExtractedHostLink(host="gdrive", direct_url=direct, filename="")

async def _extract_vikingfile(url: str) -> ExtractedHostLink:
    raise BrowserDownloadRequiredError("VikingFile requiere navegador Chromium para resolver la descarga.")


async def _extract_dropbox(url: str) -> ExtractedHostLink:
    if "dl=0" in url:
        direct = url.replace("dl=0", "dl=1")
    elif "dl=1" in url:
        direct = url
    else:
        sep = "&" if "?" in url else "?"
        direct = f"{url}{sep}dl=1"
    fname = unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "dropbox_file.mp4"
    return ExtractedHostLink(host="dropbox", direct_url=direct, filename=fname)


async def _extract_krakenfiles(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status >= 400:
        raise HostLinkError(f"Krakenfiles devolvió HTTP {status}.")
    low = (html or "").lower()
    if "file not found" in low or "file has been deleted" in low:
        raise HostLinkError("Krakenfiles: el archivo no existe o fue eliminado (404).")
    m_token = re.search(r'name="token"\s+value="([^"]+)"', html)
    m_action = re.search(r'action="(https?://[^"]*krakenfiles\.com/download/[^"]+)"', html)
    if not m_token or not m_action:
        if "just a moment" in low or "cf-browser-verification" in low or status in (403, 429, 503):
            raise BrowserDownloadRequiredError("Krakenfiles bloqueó la petición; intentando descarga con Chromium.")
        raise BrowserDownloadRequiredError("Krakenfiles requiere navegador Chromium para resolver el formulario de descarga.")
    _, post_text, _, _ = await _http_post_form_text(
        m_action.group(1),
        {"token": m_token.group(1)},
        headers={"Referer": final_url, "X-Requested-With": "XMLHttpRequest"},
        allow_redirects=True,
    )
    try:
        data = json.loads(post_text or "{}")
    except ValueError:
        data = {}
    direct = str(data.get("url") or "") if isinstance(data, dict) else ""
    if not direct:
        raise BrowserDownloadRequiredError("Krakenfiles no devolvió URL directa por API; intentando con Chromium.")
    fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "kraken_video.mp4"
    return ExtractedHostLink(host="krakenfiles", direct_url=direct, filename=fname, headers={"Referer": final_url})


_ONEFICHIER_DIRECT_RE = re.compile(r'href="(https?://[a-z0-9-]+\.1fichier\.com/[^"]+)"', re.IGNORECASE)


async def _extract_1fichier(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    low = (html or "").lower()
    if status in (403, 429, 503) and ("just a moment" in low or "cf-browser-verification" in low):
        raise BrowserDownloadRequiredError(f"1Fichier devolvió desafío Cloudflare HTTP {status}; intentando con Chromium.")
    if status >= 400:
        raise HostLinkError(f"1Fichier devolvió HTTP {status}.")
    if "accés restreint" in low or "access restricted" in low or "professional infrastructure" in low or "vpn/proxy" in low:
        raise HostLinkError("1Fichier bloquea la IP del servidor (hosting/VPS).")
    if "the requested file could not be found" in low or "le fichier demandé n'existe pas" in low:
        raise HostLinkError("El archivo solicitado no existe en 1Fichier.")
    if "password" in low and 'name="pass"' in low:
        raise HostLinkError("El enlace de 1Fichier está protegido con contraseña.")

    m_direct = _ONEFICHIER_DIRECT_RE.search(html)
    fname = ""
    m_name = re.search(r'<td[^>]*class="normal"[^>]*>([^<]{2,180})</td>', html)
    if m_name:
        fname = m_name.group(1).strip()

    if m_direct:
        direct = m_direct.group(1)
        fname = fname or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "1fichier_file"
        return ExtractedHostLink(host="1fichier", direct_url=direct, filename=fname, headers={"Referer": final_url})

    m_form = re.search(r'<form[^>]+method="post"[^>]*>(.*?)</form>', html, re.IGNORECASE | re.DOTALL)
    form_data: dict[str, str] = {}
    if m_form:
        for inp in re.finditer(r'<input[^>]+name="([^"]+)"[^>]*value="([^"]*)"', m_form.group(1), re.IGNORECASE):
            form_data[inp.group(1)] = inp.group(2)
    form_data.setdefault("dl_no_ssl", "on")
    form_data.setdefault("dlinline", "on")

    m_action = re.search(r'<form[^>]+action="([^"]+)"', html, re.IGNORECASE)
    post_url = urljoin(final_url, m_action.group(1)) if m_action else final_url
    _, post_html, post_hdrs, _ = await _http_post_form_text(
        post_url,
        form_data,
        headers={"Referer": final_url},
        allow_redirects=False,
    )
    loc = post_hdrs.get("location") or ""
    if loc and "1fichier.com" in loc:
        direct = urljoin(final_url, loc)
        fname = fname or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "1fichier_file"
        return ExtractedHostLink(host="1fichier", direct_url=direct, filename=fname, headers={"Referer": final_url})
    m_post = _ONEFICHIER_DIRECT_RE.search(post_html) or re.search(
        r'class="ok\s+btn-general[^"]*"[^>]+href="([^"]+)"', post_html, re.IGNORECASE
    )
    if m_post:
        direct = urljoin(final_url, m_post.group(1))
        fname = fname or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "1fichier_file"
        return ExtractedHostLink(host="1fichier", direct_url=direct, filename=fname, headers={"Referer": final_url})

    raise BrowserDownloadRequiredError("1Fichier requiere temporizador/navegador Chromium para generar el enlace directo.")


async def _extract_transfer_it(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    m_tid = re.search(r"/t/([A-Za-z0-9_-]{4,48})", parsed.path or "")
    if m_tid:
        xh = m_tid.group(1)
        api_hdrs = {
            "User-Agent": _UA,
            "Origin": "https://transfer.it",
            "Referer": "https://transfer.it/",
            "Content-Type": "application/json",
        }
        try:
            shared_sess = await _get_shared_aiohttp_session()
            req_hdrs = api_hdrs if shared_sess is not None else None
            sess_cm = (
                contextlib.nullcontext(shared_sess)
                if shared_sess is not None
                else aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), headers=api_hdrs)
            )
            async with sess_cm as sess:
                post_kw1: dict[str, Any] = {"json": [{"a": "f", "c": 1, "r": 1, "xnc": 1}]}
                if req_hdrs is not None:
                    post_kw1["headers"] = req_hdrs
                async with sess.post(
                    f"https://g.api.mega.co.nz/cs?id=1&x={xh}",
                    **post_kw1,
                ) as resp:
                    if resp.status in (404, 410):
                        raise HostLinkError("Transfer.it: el archivo fue eliminado o expiró (HTTP 404).")
                    list_data = await resp.json(content_type=None)
                if isinstance(list_data, int) or (
                    isinstance(list_data, list) and list_data and isinstance(list_data[0], int)
                ):
                    err_code = list_data if isinstance(list_data, int) else int(list_data[0])
                    if err_code in (-2, -6, -8, -9, -11, -16):
                        raise HostLinkError(
                            f"Transfer.it: el enlace expiró, fue eliminado o no existe (código {err_code})."
                        )
                nodes_root = list_data[0] if isinstance(list_data, list) and list_data else {}
                raw_nodes = nodes_root.get("f", []) if isinstance(nodes_root, dict) else []
                file_nodes = [
                    n for n in raw_nodes if isinstance(n, dict) and n.get("t") == 0 and n.get("h")
                ]
                if file_nodes:
                    # Priorizar el nodo solicitado por fragmento (#node_id) o el archivo más grande
                    req_node_id = (parsed.fragment or "").strip()
                    chosen = next(
                        (n for n in file_nodes if req_node_id and str(n.get("h")) == req_node_id),
                        max(file_nodes, key=lambda n: int(n.get("s") or 0)),
                    )
                    node_id = str(chosen["h"])
                    size_bytes = int(chosen.get("s") or 0)
                    fname = f"transfer_{xh}.mp4"
                    raw_at = str(chosen.get("a") or "")
                    raw_k = str(chosen.get("k") or "")
                    if raw_at and raw_k:
                        try:
                            from core.mega_dl import (
                                _b64d,
                                _load_backend,
                                decrypt_attrs,
                                fold_file_key,
                            )

                            key_b64 = raw_k.split(":", 1)[1] if ":" in raw_k else raw_k
                            full_k = _b64d(key_b64)
                            if len(full_k) >= 32:
                                f_key, _ = fold_file_key(full_k[:32])
                                attrs = decrypt_attrs(_load_backend(), f_key, raw_at)
                                dec_name = str(attrs.get("n") or "").strip()
                                if dec_name:
                                    fname = dec_name
                        except Exception as attr_exc:
                            logger.warning("No se pudo descifrar el nombre del archivo Transfer.it (%s): %s", xh, attr_exc)

                    post_kw2: dict[str, Any] = {"json": [{"a": "g", "n": node_id, "pt": 1, "g": 1, "ssl": 1}]}
                    if req_hdrs is not None:
                        post_kw2["headers"] = req_hdrs
                    async with sess.post(
                        f"https://g.api.mega.co.nz/cs?id=2&x={xh}",
                        **post_kw2,
                    ) as g_resp:
                        if g_resp.status in (404, 410):
                            raise HostLinkError("Transfer.it: el archivo fue eliminado o expiró (HTTP 404).")
                        dl_data = await g_resp.json(content_type=None)
                    dl_obj = dl_data[0] if isinstance(dl_data, list) and dl_data else dl_data
                    if isinstance(dl_obj, int) and dl_obj in (-2, -6, -8, -9, -11, -16):
                        raise HostLinkError(
                            f"Transfer.it: el enlace expiró o fue eliminado (código {dl_obj})."
                        )
                    if isinstance(dl_obj, dict):
                        direct_g = str(dl_obj.get("g") or "").strip()
                        if dl_obj.get("s"):
                            size_bytes = int(dl_obj.get("s") or size_bytes)
                        if direct_g.startswith(("http://", "https://")):
                            return ExtractedHostLink(
                                host="transfer",
                                direct_url=direct_g,
                                filename=fname,
                                size_bytes=size_bytes,
                                headers={"Referer": "https://transfer.it/", "Origin": "https://transfer.it"},
                            )
        except HostLinkError:
            raise
        except Exception as exc:
            logger.debug("Transfer.it API nativa fallback a HTML/Chromium (%s): %s", xh, exc)

    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError(f"Transfer.it: el archivo fue eliminado o no existe (HTTP {status}).")
    if status >= 400:
        raise RuntimeError(f"Transfer.it devolvió HTTP {status}.")
    low = (html or "").lower()
    if any(m in low for m in ("transfer expired", "no longer available", "file not found", "enlace expirado")):
        raise HostLinkError("Transfer.it: el enlace expiró o fue eliminado (404).")
    m = re.search(
        r'href="(https?://[^"]+(?:/download/|/dl/|download\?|\.(?:mp4|mkv|avi|rar|zip|7z))[^"]*)"',
        html,
        re.IGNORECASE,
    )
    if not m:
        m = re.search(r'(https?://[a-z0-9-]+\.(?:transfer\.it|transfer\.sh)/(?:dl|download|file)/[^"\s<>]+)', html, re.IGNORECASE)
    if m:
        direct = html_lib.unescape(m.group(1))
        if direct.rstrip("/") != final_url.rstrip("/"):
            fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "transfer_file"
            return ExtractedHostLink(host="transfer", direct_url=direct, filename=fname, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError("Transfer.it requiere navegador Chromium para obtener el enlace de descarga.")


async def _extract_videoapp(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError(f"VideoApp: el video fue eliminado o no existe (HTTP {status}).")
    if status >= 400:
        raise RuntimeError(f"VideoApp devolvió HTTP {status}.")
    m_src = re.search(r'sources:\s*\[\s*\{\s*file:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']', html, re.IGNORECASE)
    if not m_src:
        m_src = re.search(r'["\'](https?://[^"\']+\.m3u8[^"\']*)["\']', html, re.IGNORECASE)
    if not m_src:
        m_src = re.search(r'src=["\'](https?://[^"\']+\.mp4[^"\']*)["\']', html, re.IGNORECASE)
    if m_src:
        direct = html_lib.unescape(m_src.group(1))
        fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "videoapp.mp4"
        return ExtractedHostLink(host="videoapp", direct_url=direct, filename=fname, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError("VideoApp requiere navegador Chromium / sniffer para extraer el flujo.")


async def _extract_megaup(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError(f"MegaUp: el archivo fue eliminado o no existe (HTTP {status}).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"MegaUp devolvió HTTP {status}; intentando descarga con Chromium.")
    if status >= 400:
        raise RuntimeError(f"MegaUp devolvió HTTP {status}.")
    low = html.lower()
    if "file not found" in low or "archivo no encontrado" in low or "has been removed" in low:
        raise RuntimeError("El archivo no existe en MegaUp o fue eliminado.")
    m = re.search(r"""href=["'](https?://download\.megaup\.net/\?url=[^"']+)["']""", html, re.IGNORECASE)
    if not m:
        m = re.search(r"""window\.location(?:\.href)?\s*=\s*['"](https?://[^'"]+)['"]""", html, re.IGNORECASE)
    if not m:
        m = re.search(r"""href=["'](https?://[^"']*megaup\.net/(?:download|dl)/[^"']+)["']""", html, re.IGNORECASE)
    if m:
        direct = html_lib.unescape(m.group(1))
        if direct.rstrip("/") != final_url.rstrip("/"):
            fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "megaup_file"
            return ExtractedHostLink(host="megaup", direct_url=direct, filename=fname, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError("MegaUp requiere navegador Chromium para esperar el temporizador de descarga.")


async def _extract_datanodes(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    segs = [seg for seg in (parsed.path or "").split("/") if seg]
    if not segs or (len(segs) == 1 and segs[0].lower() in {"download", "login", "register", "faq", "tos"}):
        raise HostLinkError("Datanodes: el enlace no apunta a un archivo válido.")
    status, html, hdrs, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError(f"Datanodes: el archivo fue eliminado o no existe (HTTP {status}).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"Datanodes devolvió HTTP {status}; intentando descarga con Chromium.")
    if status >= 400:
        raise HostLinkError(f"Datanodes devolvió HTTP {status}.")
    low = (html or "").lower()
    if any(mk in low for mk in ("file not found", "no such file", "has been removed", "file was deleted")):
        raise HostLinkError("Datanodes: el archivo no existe o fue eliminado (404).")
    if "just a moment" in low or "cf-browser-verification" in low:
        raise BrowserDownloadRequiredError("Datanodes devolvió desafío Cloudflare; intentando descarga con Chromium.")

    fname = unquote(segs[-1]) if len(segs) >= 2 and "." in segs[-1] else f"datanodes_{segs[0]}"

    def _find_direct_dn(page_html: str) -> str:
        for pat in (
            r'href="(https?://(?:[a-z0-9-]+\.)?datanodes\.to/(?:d|dl|files)/[^"]+)"',
            r'href="(https?://[^"]+\.(?:rar|zip|7z|iso|exe|bin|tar(?:\.gz)?)(?:\?[^"]*)?)"',
            r'"url"\s*:\s*"(https?://[^"]+)"',
        ):
            m = re.search(pat, page_html, re.IGNORECASE)
            if m:
                cand = html_lib.unescape(m.group(1)).replace("\\/", "/")
                if cand.rstrip("/") != final_url.rstrip("/"):
                    return cand
        return ""

    direct = _find_direct_dn(html)
    if direct:
        return ExtractedHostLink(host="datanodes", direct_url=direct, filename=fname, headers={"Referer": final_url})

    m_form = re.search(r'<form[^>]+method=["\']?post["\']?[^>]*>(.*?)</form>', html, re.IGNORECASE | re.DOTALL)
    if m_form:
        form_data: dict[str, str] = {}
        for inp in re.finditer(r'<input[^>]+name=["\']([^"\']+)["\'][^>]*value=["\']([^"\']*)["\']', m_form.group(1), re.IGNORECASE):
            form_data[inp.group(1)] = html_lib.unescape(inp.group(2))
        if form_data:
            form_data.setdefault("method_free", "Free Download")
            if form_data.get("op") == "download1":
                form_data["op"] = "download2"
            m_act = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', html, re.IGNORECASE)
            post_url = urljoin(final_url, m_act.group(1)) if m_act else final_url
            p_status, p_html, p_hdrs, _ = await _http_post_form_text(
                post_url,
                form_data,
                headers={"Referer": final_url},
                allow_redirects=False,
            )
            loc = p_hdrs.get("location") or ""
            if loc and loc.startswith(("http://", "https://")) and loc.rstrip("/") != final_url.rstrip("/"):
                return ExtractedHostLink(host="datanodes", direct_url=loc, filename=fname, headers={"Referer": final_url})
            if p_status < 400 and p_html:
                try:
                    jdata = json.loads(p_html)
                    if isinstance(jdata, dict) and str(jdata.get("url") or "").startswith(("http://", "https://")):
                        return ExtractedHostLink(
                            host="datanodes",
                            direct_url=str(jdata["url"]),
                            filename=fname,
                            headers={"Referer": final_url},
                        )
                except ValueError as json_exc:
                    logger.debug("Datanodes respuesta no JSON en POST %s: %s", post_url[:60], json_exc)
                direct2 = _find_direct_dn(p_html)
                if direct2:
                    return ExtractedHostLink(host="datanodes", direct_url=direct2, filename=fname, headers={"Referer": final_url})

    raise BrowserDownloadRequiredError("Datanodes requiere navegador Chromium para resolver el enlace directo.")



def _decode_bunkr_xor_url(enc_b64: str, timestamp: int) -> str:
    import base64

    raw = base64.b64decode(enc_b64)
    key = f"SECRET_KEY_{int(timestamp) // 3600}".encode("utf-8")
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(raw)).decode("utf-8", errors="replace")


async def _extract_bunkr(url: str, _depth: int = 0) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status >= 400:
        raise RuntimeError(f"Bunkr devolvió HTTP {status}.")

    parsed = urlparse(final_url)
    base_origin = f"{parsed.scheme}://{parsed.netloc}"

    # Si es un álbum (/a/...), resolver el primer elemento multimedia encontrado
    if "/a/" in parsed.path and _depth == 0:
        m_item = re.search(r'href="(/(?:f|v|d|i)/[A-Za-z0-9_-]+)"', html)
        if m_item:
            return await _extract_bunkr(urljoin(base_origin, m_item.group(1)), _depth=1)

    # 1. Endpoint API /api/vs para enlaces con slug (/f/<slug>, /v/<slug>, /d/<slug>)
    m_slug = re.search(r"/(?:f|v|d|i)/([A-Za-z0-9_-]+)", parsed.path)
    if m_slug:
        slug = m_slug.group(1)
        try:
            data = None
            bunkr_hdrs = {"User-Agent": _UA, "Referer": final_url, "Content-Type": "application/json"}
            shared_sess = await _get_shared_aiohttp_session()
            if shared_sess is not None:
                async with shared_sess.post(f"{base_origin}/api/vs", headers=bunkr_hdrs, json={"slug": slug}) as resp:
                    if resp.status < 400:
                        data = await resp.json(content_type=None)
            else:
                timeout = aiohttp.ClientTimeout(total=20)
                async with aiohttp.ClientSession(timeout=timeout, headers=bunkr_hdrs) as sess:
                    async with sess.post(f"{base_origin}/api/vs", json={"slug": slug}) as resp:
                        if resp.status < 400:
                            data = await resp.json(content_type=None)
            if isinstance(data, dict):
                raw_u = str(data.get("url") or "")
                if raw_u:
                    if data.get("encrypted") and data.get("timestamp"):
                        direct = _decode_bunkr_xor_url(raw_u, int(data["timestamp"]))
                    else:
                        direct = raw_u
                    if direct.startswith(("http://", "https://")):
                        fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or f"bunkr_{slug}.mp4"
                        return ExtractedHostLink(
                            host="bunkr",
                            direct_url=direct,
                            filename=fname,
                            headers={"Referer": final_url},
                        )
        except Exception as exc:
            logger.debug("Bunkr /api/vs fallback a HTML para %s: %s", slug, exc)

    # 2. Enlace directo en etiqueta <video>, <source> o botón de descarga CDN
    for pat in (
        r'<source[^>]+src="(https?://[^"]+)"',
        r'<video[^>]+src="(https?://[^"]+)"',
        r'href="(https?://(?:get|cdn\d*|media-files\d*|taurus|burger|pizza|milkshake)[^"]*\.bunkr[^"]+)"',
        r'href="(https?://[^"]+\.(?:mp4|mkv|webm|mov|zip|rar|7z)[^"]*)"',
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            direct = m.group(1)
            fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "bunkr_video.mp4"
            return ExtractedHostLink(host="bunkr", direct_url=direct, filename=fname, headers={"Referer": final_url})

    raise RuntimeError("No se encontró el enlace directo en la página de Bunkr.")


async def _extract_qiwi(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    host_l = (parsed.hostname or "").lower()
    if host_l.endswith("spyderrock.com"):
        fname = unquote(parsed.path.rsplit("/", 1)[-1]) or "qiwi_file"
        return ExtractedHostLink(host="qiwi", direct_url=url, filename=fname, headers={"Referer": "https://qiwi.gg/"})
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError("Qiwi: el archivo no existe o fue eliminado (HTTP 404).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"Qiwi devolvió HTTP {status}; intentando descarga con Chromium.", target_url=final_url)
    if status >= 400:
        raise HostLinkError(f"Qiwi devolvió HTTP {status}.")
    low = (html or "").lower()
    if "file not found" in low or "does not exist" in low:
        raise HostLinkError("Qiwi: el archivo no existe o fue eliminado (404).")
    for pat in (
        r'(?:href|src)=["\'](https?://(?:[a-z0-9-]+\.)?spyderrock\.com/[^"\']+)["\']',
        r'(?:href|src)=["\'](https?://[^"\']+/file/[^"\']+\.(?:mp4|mkv|webm|zip|rar|7z|iso|apk|exe)[^"\']*)["\']',
        r'<source[^>]+src=["\'](https?://[^"\']+)["\']',
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            direct = html_lib.unescape(m.group(1))
            fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "qiwi_file"
            return ExtractedHostLink(host="qiwi", direct_url=direct, filename=fname, headers={"Referer": final_url})
    m_title = re.search(r"<h1[^>]*>([^<]{2,180})</h1>", html, re.IGNORECASE)
    slug = (parsed.path or "").rstrip("/").rsplit("/", 1)[-1]
    if slug and m_title:
        ext_m = re.search(r"\.([A-Za-z0-9]{2,5})$", m_title.group(1).strip())
        if ext_m:
            guess_cdn = f"https://spyderrock.com/{slug}.{ext_m.group(1).lower()}"
            ok_b, _, fu, sz, _ = await _probe_direct_binary(guess_cdn, {"Referer": final_url})
            if ok_b:
                return ExtractedHostLink(
                    host="qiwi",
                    direct_url=fu,
                    filename=html_lib.unescape(m_title.group(1).strip()),
                    size_bytes=sz,
                    headers={"Referer": final_url},
                )
    raise BrowserDownloadRequiredError("Qiwi requiere navegador Chromium para obtener el enlace directo.", target_url=final_url)


def _extract_terabox_surl(url: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if qs.get("surl"):
        return str(qs["surl"][0]).strip()
    m = re.search(r"/s/1?([A-Za-z0-9_-]{6,48})", parsed.path or "")
    if m:
        return m.group(1)
    m2 = re.search(r"/sharing/link\?surl=([A-Za-z0-9_-]+)", url)
    if m2:
        return m2.group(1)
    return ""


async def _fetch_terabox_list(url: str) -> tuple[str, list[dict[str, Any]]]:
    surl = _extract_terabox_surl(url)
    if not surl:
        raise HostLinkError("Terabox: enlace inválido o sin identificador `surl`.")
    parsed = urlparse(url)
    origin = f"{parsed.scheme or 'https'}://{parsed.netloc or 'www.terabox.com'}"
    api_url = f"{origin}/api/shorturlinfo?app_id=250528&shorturl={quote(surl)}&root=1"
    status, txt, _, final_url = await _http_get_text(api_url, headers={"Referer": url})
    if status in (404, 410):
        raise HostLinkError("Terabox: el enlace expiró o no existe (404).")
    try:
        data = json.loads(txt or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    errno = data.get("errno")
    if errno in (-6, -9, -12, 400141, 400142):
        raise HostLinkError("Terabox: el enlace fue eliminado o expiró.")
    raw_list = data.get("list") if isinstance(data.get("list"), list) else []
    files = [it for it in raw_list if isinstance(it, dict) and int(it.get("isdir") or 0) == 0 and it.get("dlink")]
    if files:
        title = str(data.get("title") or files[0].get("server_filename") or surl)
        return title, files
    if status in (403, 429, 503) or errno not in (None, 0):
        raise BrowserDownloadRequiredError("Terabox requiere Chromium/cookies de sesión para obtener `dlink`.", target_url=url)
    raise BrowserDownloadRequiredError("Terabox no expuso `dlink` público directo; intentando con Chromium.", target_url=url)


async def _extract_terabox(url: str) -> ExtractedHostLink:
    _, files = await _fetch_terabox_list(url)
    chosen = max(files, key=lambda it: int(it.get("size") or 0))
    direct = str(chosen["dlink"])
    fname = str(chosen.get("server_filename") or "terabox_file")
    size = int(chosen.get("size") or 0)
    return ExtractedHostLink(
        host="terabox",
        direct_url=direct,
        filename=fname,
        size_bytes=size,
        headers={"Referer": "https://www.terabox.com/"},
    )


async def _extract_yandex(url: str) -> ExtractedHostLink:
    api_meta = f"https://cloud-api.yandex.net/v1/disk/public/resources?public_key={quote(url, safe='')}"
    st_m, txt_m, _, _ = await _http_get_text(api_meta)
    if st_m in (404, 410):
        raise HostLinkError("Yandex Disk: el enlace público no existe o fue eliminado (404).")
    meta: dict[str, Any] = {}
    with contextlib.suppress(ValueError):
        meta = json.loads(txt_m or "{}") if isinstance(txt_m, str) else {}
    fname = str(meta.get("name") or "") if isinstance(meta, dict) else ""
    size = int(meta.get("size") or 0) if isinstance(meta, dict) else 0

    api_dl = f"https://cloud-api.yandex.net/v1/disk/public/resources/download?public_key={quote(url, safe='')}"
    st_d, txt_d, _, _ = await _http_get_text(api_dl)
    if st_d in (404, 410):
        raise HostLinkError("Yandex Disk: archivo no encontrado (404).")
    if st_d in (403, 429):
        raise BrowserDownloadRequiredError(f"Yandex Disk devolvió HTTP {st_d}; intentando con Chromium.", target_url=url)
    try:
        dl_data = json.loads(txt_d or "{}")
    except ValueError:
        dl_data = {}
    href = str(dl_data.get("href") or "") if isinstance(dl_data, dict) else ""
    if href.startswith(("http://", "https://")):
        fname = fname or unquote(urlparse(href).path.rsplit("/", 1)[-1]) or "yandex_file"
        return ExtractedHostLink(host="yandex", direct_url=href, filename=fname, size_bytes=size)
    raise BrowserDownloadRequiredError("Yandex Disk requiere navegador Chromium para resolver la descarga.", target_url=url)


def _archive_best_files(item_id: str, files: list[dict[str, Any]]) -> list[tuple[str, int, str]]:
    skip_exts = (".xml", ".sqlite", ".torrent", ".txt", ".json", ".jpg", ".jpeg", ".png", ".gif", ".thumb")
    pref_exts = (".mp4", ".mkv", ".avi", ".mov", ".webm", ".zip", ".rar", ".7z", ".iso", ".epub", ".pdf", ".mp3", ".flac")
    out: list[tuple[int, int, str, str]] = []
    for f in files:
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "").strip()
        if not name or name.endswith("/"):
            continue
        low = name.lower()
        if "_thumbs/" in low or low.endswith("_meta.xml") or low.endswith("_files.xml"):
            continue
        sz = int(f.get("size") or 0) if str(f.get("size") or "").isdigit() else 0
        tier = 2 if low.endswith(pref_exts) else (0 if low.endswith(skip_exts) else 1)
        dl_url = f"https://archive.org/download/{quote(item_id)}/{quote(name, safe='/._-()[]')}"
        out.append((tier, sz, name, dl_url))
    out.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [(n, sz, u) for _, sz, n, u in out]


async def _extract_archive(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    path = parsed.path or ""
    if "/download/" in path:
        fname = unquote(path.rstrip("/").rsplit("/", 1)[-1]) or "archive_file"
        return ExtractedHostLink(host="archive", direct_url=url, filename=fname)
    m_det = re.search(r"/(?:details|embed)/([^/?#]+)", path)
    if not m_det:
        fname = unquote(path.rstrip("/").rsplit("/", 1)[-1]) or "archive_file"
        return ExtractedHostLink(host="archive", direct_url=url, filename=fname)
    item_id = m_det.group(1)
    st, txt, _, _ = await _http_get_text(f"https://archive.org/metadata/{quote(item_id)}")
    if st in (404, 410):
        raise HostLinkError("Archive.org: elemento no encontrado (404).")
    try:
        meta = json.loads(txt or "{}")
    except ValueError:
        meta = {}
    files = meta.get("files") if isinstance(meta, dict) else None
    if isinstance(files, list):
        ranked = _archive_best_files(item_id, files)
        if ranked:
            name, sz, dl_url = ranked[0]
            return ExtractedHostLink(host="archive", direct_url=dl_url, filename=name, size_bytes=sz)
    raise HostLinkError("Archive.org: no se encontraron archivos descargables en este elemento.")


async def _extract_xfss_host(url: str, host_label: str) -> ExtractedHostLink:
    """Extractor genérico para servidores basados en XFileSharing (Send.cm, Hexload, Usersdrive, Uploady, Bowfile...)."""
    parsed = urlparse(url)
    segs = [s for s in (parsed.path or "").split("/") if s]
    fname_guess = unquote(segs[-1]) if len(segs) >= 2 and "." in segs[-1] else f"{host_label}_file"
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError(f"{host_label}: el archivo no existe o fue eliminado (HTTP {status}).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"{host_label} devolvió HTTP {status}; intentando descarga con Chromium.", target_url=final_url)
    if status >= 400:
        raise HostLinkError(f"{host_label} devolvió HTTP {status}.")
    low = (html or "").lower()
    if any(m in low for m in ("file not found", "no such file", "file was deleted", "has been removed")):
        raise HostLinkError(f"{host_label}: el archivo no existe o fue eliminado (404).")
    if ("just a moment" in low and "cf-browser-verification" in low):
        raise BrowserDownloadRequiredError(f"{host_label} bloqueó con Cloudflare; intentando descarga con Chromium.", target_url=final_url)

    def _find_direct(page_html: str) -> str:
        for pat in (
            r'href="(https?://[^"]+\.(?:mp4|mkv|avi|webm|rar|zip|7z|iso|apk|exe|bin|pdf|epub)(?:\?[^"]*)?)"',
            r'<a[^>]+id=["\']?(?:downloadbtn|direct_link)["\']?[^>]+href=["\'](https?://[^"\']+)["\']',
        ):
            m = re.search(pat, page_html, re.IGNORECASE)
            if m:
                cand = html_lib.unescape(m.group(1))
                if cand.rstrip("/") != final_url.rstrip("/"):
                    return cand
        return ""

    direct = _find_direct(html)
    if direct:
        fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or fname_guess
        return ExtractedHostLink(host=host_label, direct_url=direct, filename=fname, headers={"Referer": final_url})

    m_form = re.search(r'(<form[^>]+method=["\']?post["\']?[^>]*>)(.*?)</form>', html, re.IGNORECASE | re.DOTALL)
    if m_form:
        form_open_tag = m_form.group(1)
        form_body = m_form.group(2)
        form_data: dict[str, str] = {}
        for inp in re.finditer(r'<input[^>]+name=["\']([^"\']+)["\'][^>]*value=["\']([^"\']*)["\']', form_body, re.IGNORECASE):
            form_data[inp.group(1)] = html_lib.unescape(inp.group(2))
        if form_data:
            form_data.setdefault("method_free", "Free Download")
            if form_data.get("op") == "download1":
                form_data["op"] = "download2"
            m_act = re.search(r'action=["\']([^"\']+)["\']', form_open_tag, re.IGNORECASE)
            post_url = urljoin(final_url, html_lib.unescape(m_act.group(1))) if m_act else final_url
            p_status, p_html, p_hdrs, _ = await _http_post_form_text(
                post_url,
                form_data,
                headers={"Referer": final_url},
                allow_redirects=False,
            )
            loc = p_hdrs.get("location") or ""
            if loc and loc.startswith(("http://", "https://")) and loc.rstrip("/") != final_url.rstrip("/"):
                fname = unquote(urlparse(loc).path.rsplit("/", 1)[-1]) or fname_guess
                return ExtractedHostLink(host=host_label, direct_url=loc, filename=fname, headers={"Referer": final_url})
            if p_status < 400 and p_html:
                direct2 = _find_direct(p_html)
                if direct2:
                    fname = unquote(urlparse(direct2).path.rsplit("/", 1)[-1]) or fname_guess
                    return ExtractedHostLink(host=host_label, direct_url=direct2, filename=fname, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError(f"{host_label} requiere navegador Chromium para resolver la descarga.", target_url=final_url)


async def _extract_workupload(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    m = re.search(r"/(?:file|start)/([A-Za-z0-9]+)", parsed.path or "")
    if not m:
        raise HostLinkError("Workupload: URL no válida.")
    fid = m.group(1)
    status, html, _, final_url = await _http_get_text(f"https://workupload.com/file/{fid}")
    if status in (404, 410):
        raise HostLinkError("Workupload: el archivo no existe o fue eliminado (404).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"Workupload devolvió HTTP {status}; intentando con Chromium.", target_url=url)
    low = (html or "").lower()
    if "file not found" in low or "this file does not exist" in low:
        raise HostLinkError("Workupload: el archivo no existe o fue eliminado (404).")
    fname = f"workupload_{fid}"
    m_fn = re.search(r'<h1[^>]*class="[^"]*fileName[^"]*"[^>]*>([^<]+)</h1>', html, re.IGNORECASE)
    if m_fn:
        fname = html_lib.unescape(m_fn.group(1)).strip()
    api_st, api_txt, _, _ = await _http_get_text(
        f"https://workupload.com/api/file/getDownloadServer/{fid}",
        headers={"Referer": final_url, "X-Requested-With": "XMLHttpRequest"},
    )
    if api_st < 400 and api_txt:
        try:
            payload = json.loads(api_txt)
            dl_u = str(((payload.get("data") or {}) if isinstance(payload, dict) else {}).get("url") or "")
            if dl_u.startswith(("http://", "https://")):
                return ExtractedHostLink(host="workupload", direct_url=dl_u, filename=fname, headers={"Referer": final_url})
        except ValueError:
            pass
    raise BrowserDownloadRequiredError("Workupload requiere Chromium para generar el enlace del servidor.", target_url=url)


async def _extract_modsfire(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError("ModsFire: el archivo no existe o fue eliminado (404).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"ModsFire devolvió HTTP {status}; intentando con Chromium.", target_url=url)
    m_dl = re.search(r'href="(https?://modsfire\.com/d/[A-Za-z0-9_-]+)"', html, re.IGNORECASE)
    if m_dl:
        d_url = html_lib.unescape(m_dl.group(1))
        ok_b, sc, fu, sz, cdn_fn = await _probe_direct_binary(d_url, {"Referer": final_url})
        if ok_b:
            fname = cdn_fn or unquote(urlparse(fu).path.rsplit("/", 1)[-1]) or "modsfire_file"
            return ExtractedHostLink(host="modsfire", direct_url=fu, filename=fname, size_bytes=sz, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError("ModsFire requiere navegador Chromium para resolver la descarga.", target_url=url)


async def _extract_simple_or_browser_host(
    url: str,
    host_label: str,
    *,
    cdn_patterns: tuple[str, ...] = (),
) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError(f"{host_label}: el archivo fue eliminado o no existe (HTTP {status}).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"{host_label} devolvió HTTP {status}; intentando con Chromium.", target_url=url)
    low = (html or "").lower()
    if any(m in low for m in ("file not found", "has been deleted", "no longer available", "does not exist")):
        raise HostLinkError(f"{host_label}: el archivo no existe o fue eliminado (404).")
    for pat in (
        *cdn_patterns,
        r'(?:href|src)=["\'](https?://[^"\']+\.(?:mp4|mkv|webm|zip|rar|7z|iso|apk|exe|tar\.gz)(?:\?[^"\']*)?)["\']',
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            cand = html_lib.unescape(m.group(1))
            if cand.rstrip("/") != final_url.rstrip("/"):
                fname = unquote(urlparse(cand).path.rsplit("/", 1)[-1]) or f"{host_label}_file"
                return ExtractedHostLink(host=host_label, direct_url=cand, filename=fname, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError(f"{host_label} requiere navegador Chromium para obtener el enlace directo.", target_url=url)


async def _extract_rootz(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    segs = [s for s in (parsed.path or "").split("/") if s]
    short = segs[-1] if segs else ""
    if short:
        api_st, api_txt, _, _ = await _http_get_text(f"https://www.rootz.so/api/files/download-by-short/{quote(short)}")
        if api_st < 400 and api_txt:
            try:
                data = json.loads(api_txt)
                if isinstance(data, dict):
                    dl_u = str(data.get("url") or (data.get("data") or {}).get("url") or "")
                    if dl_u.startswith(("http://", "https://")):
                        fname = str(data.get("fileName") or data.get("name") or unquote(urlparse(dl_u).path.rsplit("/", 1)[-1]) or f"rootz_{short}")
                        return ExtractedHostLink(host="rootz", direct_url=dl_u, filename=fname, headers={"Referer": url})
            except ValueError:
                pass
    return await _extract_simple_or_browser_host(url, "rootz")


async def _fetch_swisstransfer_items(url: str) -> tuple[str, str, list[dict[str, Any]]]:
    parsed = urlparse(url)
    m = re.search(r"/d/([A-Za-z0-9-]+)", parsed.path or "")
    if not m:
        raise HostLinkError("SwissTransfer: enlace no válido.")
    tid = m.group(1)
    st, txt, _, _ = await _http_get_text(f"https://www.swisstransfer.com/api/links/{tid}")
    if st in (404, 410):
        raise HostLinkError("SwissTransfer: el enlace expiró o no existe (404).")
    try:
        payload = json.loads(txt or "{}")
    except ValueError:
        payload = {}
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        raise BrowserDownloadRequiredError("SwissTransfer no devolvió metadatos; intentando con Chromium.", target_url=url)
    dl_host = str(data.get("downloadHost") or "").strip()
    container = data.get("container") if isinstance(data.get("container"), dict) else {}
    files = container.get("files") if isinstance(container.get("files"), list) else []
    if not dl_host or not files:
        raise HostLinkError("SwissTransfer: el enlace expiró o no contiene archivos.")
    return dl_host, tid, [f for f in files if isinstance(f, dict) and f.get("UUID")]


async def _extract_swisstransfer(url: str) -> ExtractedHostLink:
    dl_host, tid, files = await _fetch_swisstransfer_items(url)
    chosen = max(files, key=lambda f: int(f.get("fileSizeInBytes") or 0))
    f_uuid = str(chosen["UUID"])
    fname = str(chosen.get("fileName") or f"swisstransfer_{f_uuid}")
    size = int(chosen.get("fileSizeInBytes") or 0)
    direct = f"https://{dl_host}/api/download/{tid}/{f_uuid}"
    return ExtractedHostLink(host="swisstransfer", direct_url=direct, filename=fname, size_bytes=size)


async def _extract_catbox(url: str) -> ExtractedHostLink:
    fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "catbox_file"
    return ExtractedHostLink(host="catbox", direct_url=url, filename=fname)


async def _extract_tmpfiles(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    path = parsed.path or ""
    direct = url if path.startswith("/dl/") else f"{parsed.scheme or 'https'}://{parsed.netloc}/dl{path}"
    fname = unquote(path.rstrip("/").rsplit("/", 1)[-1]) or "tmpfiles_file"
    return ExtractedHostLink(host="tmpfiles", direct_url=direct, filename=fname)


async def _extract_filebin(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    segs = [s for s in (parsed.path or "").split("/") if s]
    if len(segs) >= 2:
        return ExtractedHostLink(host="filebin", direct_url=url, filename=unquote(segs[-1]))
    if len(segs) == 1:
        bin_id = segs[0]
        st, html, _, _ = await _http_get_text(url)
        if st in (404, 410):
            raise HostLinkError("Filebin: el contenedor expiró o no existe (404).")
        for pat in (
            rf'href=["\'](https?://filebin\.net/{re.escape(bin_id)}/[^"\'?#]+)["\']',
            rf'href=["\'](/{re.escape(bin_id)}/[^"\'?#]+)["\']',
        ):
            for m in re.finditer(pat, html, re.IGNORECASE):
                raw_cand = html_lib.unescape(m.group(1))
                cand = raw_cand if raw_cand.startswith(("http://", "https://")) else f"https://filebin.net{raw_cand}"
                if cand.rstrip("/").lower().endswith(("/archive", "/zip", "/tar")):
                    continue
                return ExtractedHostLink(host="filebin", direct_url=cand, filename=unquote(cand.rsplit("/", 1)[-1]))
    raise HostLinkError("Filebin: no se encontró archivo descargable.")


async def _extract_direct_binary_host(url: str, host_label: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    fname = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1]) or f"{host_label}_file"
    return ExtractedHostLink(host=host_label, direct_url=url, filename=fname)


async def _extract_huggingface(url: str) -> ExtractedHostLink:
    direct = re.sub(r"/blob/", "/resolve/", url, count=1)
    parsed = urlparse(direct)
    fname = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1]) or "hf_file"
    return ExtractedHostLink(host="huggingface", direct_url=direct, filename=fname)


async def _extract_sourceforge(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    host_low = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host_low == "downloads.sourceforge.net":
        fname = unquote(path.rstrip("/").rsplit("/", 1)[-1]) or "sourceforge_file"
        return ExtractedHostLink(host="sourceforge", direct_url=url, filename=fname)
    if "/files/" not in path.lower() and not path.lower().endswith("/download"):
        raise HostLinkError("SourceForge: el enlace no apunta a un archivo descargable.")
    dl_url = url if path.rstrip("/").lower().endswith("/download") else f"{url.rstrip('/')}/download"
    clean_path = path.rstrip("/")
    if clean_path.lower().endswith("/download"):
        clean_path = clean_path[:-9]
    fname = unquote(clean_path.rsplit("/", 1)[-1]) or "sourceforge_file"
    ok_b, sc, fu, sz, cdn_fn = await _probe_direct_binary(dl_url, {"Referer": "https://sourceforge.net/"})
    if ok_b:
        return ExtractedHostLink(
            host="sourceforge",
            direct_url=fu,
            filename=cdn_fn or fname,
            size_bytes=sz,
            headers={"Referer": "https://sourceforge.net/"},
        )
    if sc in (404, 410):
        raise HostLinkError("SourceForge: el archivo no existe o fue eliminado (404).")
    return ExtractedHostLink(host="sourceforge", direct_url=dl_url, filename=fname, headers={"Referer": "https://sourceforge.net/"})


async def _fetch_filemail_items(url: str) -> tuple[str, list[dict[str, Any]]]:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    tid = str((qs.get("id") or qs.get("transferid") or [""])[0]).strip()
    if not tid:
        m = re.search(r"/d/([A-Za-z0-9_-]+)", parsed.path or "")
        tid = m.group(1) if m else ""
    if not tid:
        raise HostLinkError("Filemail: enlace inválido o sin identificador.")
    api_url = f"https://www.filemail.com/api/transfer/get?transferid={quote(tid)}"
    st, txt, _, _ = await _http_get_text(api_url, headers={"Referer": url})
    if st in (404, 410):
        raise HostLinkError("Filemail: la transferencia expiró o no existe (404).")
    try:
        data = json.loads(txt or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        raise BrowserDownloadRequiredError("Filemail no devolvió metadatos válidos; intentando con Chromium.", target_url=url)
    raw_files = data.get("files") if isinstance(data.get("files"), list) else []
    files = [
        f
        for f in raw_files
        if isinstance(f, dict) and str(f.get("downloadurl") or f.get("url") or "").startswith(("http://", "https://"))
    ]
    if files:
        title = str(data.get("subject") or data.get("transfername") or f"Filemail {tid[:8]}")
        return title, files
    raise BrowserDownloadRequiredError("Filemail requiere Chromium para resolver la descarga.", target_url=url)


async def _extract_filemail(url: str) -> ExtractedHostLink:
    _, files = await _fetch_filemail_items(url)
    chosen = max(files, key=lambda f: int(f.get("size") or 0))
    direct = str(chosen.get("downloadurl") or chosen.get("url"))
    fname = str(chosen.get("name") or chosen.get("filename") or unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "filemail_file")
    size = int(chosen.get("size") or 0)
    return ExtractedHostLink(host="filemail", direct_url=direct, filename=fname, size_bytes=size, headers={"Referer": url})


async def _extract_onedrive(url: str) -> ExtractedHostLink:
    target = url
    encoded = base64.urlsafe_b64encode(target.encode("utf-8")).decode("ascii").rstrip("=")
    api_url = f"https://api.onedrive.com/v1.0/shares/u!{encoded}/root/content"
    ok_b, sc, fu, sz, cdn_fn = await _probe_direct_binary(api_url, {"Referer": "https://onedrive.live.com/"})
    if ok_b:
        fname = cdn_fn or unquote(urlparse(fu).path.rsplit("/", 1)[-1]) or "onedrive_file"
        return ExtractedHostLink(host="onedrive", direct_url=fu, filename=fname, size_bytes=sz)
    if sc in (404, 410):
        raise HostLinkError("OneDrive: el enlace expiró o no existe (404).")
    if "download=" not in target.lower() and "onedrive.live.com" in target.lower():
        sep = "&" if "?" in target else "?"
        alt_url = f"{target}{sep}download=1"
        ok_a, _, fu_a, sz_a, fn_a = await _probe_direct_binary(alt_url, {"Referer": "https://onedrive.live.com/"})
        if ok_a:
            fname = fn_a or unquote(urlparse(fu_a).path.rsplit("/", 1)[-1]) or "onedrive_file"
            return ExtractedHostLink(host="onedrive", direct_url=fu_a, filename=fname, size_bytes=sz_a)
    raise BrowserDownloadRequiredError("OneDrive requiere navegador Chromium para resolver la descarga.", target_url=target)


async def _extract_filesfm(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    fid = str((qs.get("i") or [""])[0]).strip()
    if not fid:
        m = re.search(r"/u/([A-Za-z0-9_-]+)", parsed.path or "")
        fid = m.group(1) if m else ""
    if fid:
        dl_url = f"https://files.fm/down.php?i={quote(fid)}"
        ok_b, sc, fu, sz, cdn_fn = await _probe_direct_binary(dl_url, {"Referer": url})
        if ok_b:
            fname = cdn_fn or unquote(urlparse(fu).path.rsplit("/", 1)[-1]) or f"filesfm_{fid}"
            return ExtractedHostLink(host="filesfm", direct_url=fu, filename=fname, size_bytes=sz, headers={"Referer": url})
        if sc in (404, 410):
            raise HostLinkError("Files.fm: el archivo no existe o expiró (404).")
    return await _extract_simple_or_browser_host(
        url,
        "filesfm",
        cdn_patterns=(r'href=["\'](https?://[^"\']*files\.fm/down\.php\?[^"\']+)["\']',),
    )


async def _extract_wetransfer(url: str) -> ExtractedHostLink:
    status, _, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError("WeTransfer: el enlace expiró o no existe (404).")
    raise BrowserDownloadRequiredError("WeTransfer requiere navegador Chromium para descargar el paquete.", target_url=final_url or url)


async def _extract_sendspace(url: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError("Sendspace: el archivo no existe o fue eliminado (404).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"Sendspace devolvió HTTP {status}; intentando con Chromium.", target_url=final_url)
    low = (html or "").lower()
    if "file you requested has been deleted" in low or "file not found" in low:
        raise HostLinkError("Sendspace: el archivo no existe o fue eliminado (404).")
    m = re.search(r'id=["\']download_button["\'][^>]*href=["\'](https?://[^"\']+)["\']', html, re.IGNORECASE)
    if not m:
        m = re.search(r'href=["\'](https?://fs\d+\.sendspace\.com/dl/[^"\']+)["\']', html, re.IGNORECASE)
    if m:
        direct = html_lib.unescape(m.group(1))
        fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or "sendspace_file"
        return ExtractedHostLink(host="sendspace", direct_url=direct, filename=fname, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError("Sendspace requiere Chromium para obtener el enlace directo.", target_url=final_url)


async def _extract_fireload(url: str) -> ExtractedHostLink:
    return await _extract_simple_or_browser_host(
        url,
        "fireload",
        cdn_patterns=(
            r'href=["\'](https?://(?:www\.)?fireload\.com/[^"\']+/download[^"\']*)["\']',
            r'href=["\'](https?://[^"\']*fireload[^"\']+/d/[^"\']+)["\']',
        ),
    )


async def _extract_fileditch(url: str) -> ExtractedHostLink:
    return await _extract_simple_or_browser_host(
        url,
        "fileditch",
        cdn_patterns=(
            r'class=["\'][^"\']*download-button[^"\']*["\'][^>]*href=["\'](https?://[^"\']+)["\']',
            r'href=["\'](https?://[^"\']*fileditch[^"\']+/[^"\']+\.[A-Za-z0-9]{2,5}(?:\?[^"\']*)?)["\']',
        ),
    )


async def _extract_gigafile(url: str) -> ExtractedHostLink:
    parsed = urlparse(url)
    segs = [s for s in (parsed.path or "").split("/") if s]
    fid = segs[-1] if segs else ""
    if fid:
        dl_url = f"{parsed.scheme or 'https'}://{parsed.netloc}/download.php?file={quote(fid)}"
        ok_b, sc, fu, sz, cdn_fn = await _probe_direct_binary(dl_url, {"Referer": url})
        if ok_b:
            fname = cdn_fn or unquote(urlparse(fu).path.rsplit("/", 1)[-1]) or f"gigafile_{fid}"
            return ExtractedHostLink(host="gigafile", direct_url=fu, filename=fname, size_bytes=sz, headers={"Referer": url})
        if sc in (404, 410):
            raise HostLinkError("GigaFile: el archivo expiró o no existe (404).")
    return await _extract_simple_or_browser_host(
        url,
        "gigafile",
        cdn_patterns=(r'href=["\'](https?://[^"\']*gigafile\.nu/download\.php\?[^"\']+)["\']',),
    )


async def _extract_video_embed_host(url: str, host_label: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status in (404, 410):
        raise HostLinkError(f"{host_label}: el video fue eliminado o no existe (HTTP {status}).")
    if status in (403, 429, 503):
        raise BrowserDownloadRequiredError(f"{host_label} devolvió HTTP {status}; intentando con Chromium.", target_url=url)
    low = (html or "").lower()
    if any(m in low for m in ("video not found", "file not found", "file was deleted", "we can't find the file")):
        raise HostLinkError(f"{host_label}: el video fue eliminado o no existe (404).")
    for pat in (
        r'sources:\s*\[\s*\{\s*file:\s*["\'](https?://[^"\']+\.(?:m3u8|mp4)[^"\']*)["\']',
        r'["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
        r'MDCore\.wurl\s*=\s*["\'](//[^"\']+|https?://[^"\']+)["\']',
        r'<source[^>]+src=["\'](https?://[^"\']+\.mp4[^"\']*)["\']',
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            raw_u = html_lib.unescape(m.group(1))
            direct = f"https:{raw_u}" if raw_u.startswith("//") else raw_u
            fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or f"{host_label}.mp4"
            return ExtractedHostLink(host=host_label, direct_url=direct, filename=fname, headers={"Referer": final_url})
    raise BrowserDownloadRequiredError(f"{host_label} requiere navegador Chromium para extraer el enlace.", target_url=url)


async def _extract_generic_host(url: str, host_name: str) -> ExtractedHostLink:
    status, html, _, final_url = await _http_get_text(url)
    if status >= 400:
        raise RuntimeError(f"{host_name} devolvió HTTP {status}.")
    m = re.search(r'(?:href|src)="(https?://[^"]+\.(?:mp4|mkv|webm|zip|rar|7z)[^"]*)"', html, re.IGNORECASE)
    if not m:
        raise RuntimeError(f"No se encontró enlace directo en {host_name}.")
    direct = m.group(1)
    fname = unquote(urlparse(direct).path.rsplit("/", 1)[-1]) or f"{host_name}_file"
    return ExtractedHostLink(host=host_name, direct_url=direct, filename=fname, headers={"Referer": final_url})


async def _extract_mega(url: str) -> ExtractedHostLink:
    # Solo metadatos: el contenido de Mega está cifrado y se descarga con core/mega_dl.download_mega_url.
    fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "mega_file"
    return ExtractedHostLink(host="mega", direct_url=url, filename=fname)


async def expand_host_folder(url: str, bin_dir: Path | None = None) -> HostFolder | None:
    """Lista los archivos de un enlace de carpeta (GoFile /d/..., Mega /folder/...).

    Devuelve None si el enlace no es una carpeta de un host con soporte. Cada item trae una URL
    que se puede encolar como trabajo independiente y que se re-resuelve al descargar.
    """
    host = identify_file_host(url)
    if host == "gofile":
        parsed = urlparse(url)
        m = re.search(r"/d/([A-Za-z0-9_-]+)", parsed.path or "")
        if not m or parsed.fragment:
            return None
        content_id = m.group(1)
        title, items = await _gofile_list(content_id)
        return HostFolder(
            host="gofile",
            title=title,
            items=[
                HostFolderItem(
                    name=it.filename,
                    size=it.size_bytes,
                    url=f"https://gofile.io/d/{content_id}#{it.item_id}" if it.item_id else it.direct_url,
                    rel_path=it.rel_path,
                )
                for it in items
            ],
        )
    if host == "mega":
        from core.mega_dl import parse_mega_url, probe_mega

        if parse_mega_url(url).kind != "folder":
            return None
        listing = await probe_mega(url, bin_dir)
        return HostFolder(
            host="mega",
            title=listing.name,
            items=[HostFolderItem(name=n.name, size=n.size, url=n.url, rel_path=n.rel_path) for n in listing.nodes],
            skipped=listing.skipped,
        )
    if host == "transfer":
        parsed_t = urlparse(url)
        if parsed_t.fragment:
            return None
        m_tid = re.search(r"/t/([A-Za-z0-9_-]{4,48})", parsed_t.path or "")
        if not m_tid:
            return None
        xh = m_tid.group(1)
        api_hdrs = {
            "User-Agent": _UA,
            "Origin": "https://transfer.it",
            "Referer": "https://transfer.it/",
            "Content-Type": "application/json",
        }
        try:
            shared_sess = await _get_shared_aiohttp_session()
            if shared_sess is not None:
                async with shared_sess.post(
                    f"https://g.api.mega.co.nz/cs?id=1&x={xh}",
                    headers=api_hdrs,
                    json=[{"a": "f", "c": 1, "r": 1, "xnc": 1}],
                ) as resp:
                    if resp.status >= 400:
                        return None
                    list_data = await resp.json(content_type=None)
            else:
                timeout = aiohttp.ClientTimeout(total=20)
                async with aiohttp.ClientSession(timeout=timeout, headers=api_hdrs) as sess:
                    async with sess.post(
                        f"https://g.api.mega.co.nz/cs?id=1&x={xh}",
                        json=[{"a": "f", "c": 1, "r": 1, "xnc": 1}],
                    ) as resp:
                        if resp.status >= 400:
                            return None
                        list_data = await resp.json(content_type=None)
            nodes_root = list_data[0] if isinstance(list_data, list) and list_data else {}
            raw_nodes = nodes_root.get("f", []) if isinstance(nodes_root, dict) else []
            file_nodes = [n for n in raw_nodes if isinstance(n, dict) and n.get("t") == 0 and n.get("h")]
            if len(file_nodes) < 2:
                return None
            tf_items: list[HostFolderItem] = []
            from core.mega_dl import _b64d, _load_backend, decrypt_attrs, fold_file_key

            backend = None
            with contextlib.suppress(Exception):
                backend = _load_backend()
            for idx_n, n in enumerate(file_nodes, 1):
                nid = str(n["h"])
                sz = int(n.get("s") or 0)
                fname = f"transfer_{idx_n:02d}.bin"
                raw_at = str(n.get("a") or "")
                raw_k = str(n.get("k") or "")
                if backend is not None and raw_at and raw_k:
                    with contextlib.suppress(Exception):
                        key_b64 = raw_k.split(":", 1)[1] if ":" in raw_k else raw_k
                        full_k = _b64d(key_b64)
                        if len(full_k) >= 32:
                            f_key, _ = fold_file_key(full_k[:32])
                            attrs = decrypt_attrs(backend, f_key, raw_at)
                            dec_name = str(attrs.get("n") or "").strip()
                            if dec_name:
                                fname = dec_name
                tf_items.append(
                    HostFolderItem(
                        name=fname,
                        size=sz,
                        url=f"https://transfer.it/t/{xh}#{nid}",
                        rel_path=fname,
                    )
                )
            tf_items.sort(key=lambda it: it.name.lower())
            return HostFolder(host="transfer", title=f"Transfer.it {xh}", items=tf_items)
        except Exception as exc:
            logger.debug("Transfer.it folder expand falló (%s): %s", xh, exc)
            return None
    if host == "megaup" and "/folder/" in (urlparse(url).path or "").lower():
        status, html, _, final_url = await _http_get_text(url)
        if status >= 400:
            return None
        items: list[HostFolderItem] = []
        m_load = re.search(r"loadImages\(\s*['\"]folder['\"]\s*,\s*['\"]?(\d+)['\"]?", html)
        parsed_u = urlparse(final_url)
        origin = f"{parsed_u.scheme}://{parsed_u.netloc}"
        if m_load:
            folder_id = m_load.group(1)
            try:
                mu_hdrs = {"User-Agent": _UA, "Referer": final_url}
                mu_data = {"pageType": "folder", "nodeId": folder_id, "pageStart": "1", "perPage": "200", "filterOrderBy": "order_by_filename_asc"}
                shared_sess = await _get_shared_aiohttp_session()
                if shared_sess is not None:
                    async with shared_sess.post(
                        f"{origin}/account/ajax/load_files",
                        headers=mu_hdrs,
                        data=mu_data,
                    ) as resp:
                        payload = await resp.json(content_type=None)
                else:
                    timeout = aiohttp.ClientTimeout(total=20)
                    async with aiohttp.ClientSession(timeout=timeout, headers=mu_hdrs) as sess:
                        async with sess.post(
                            f"{origin}/account/ajax/load_files",
                            data=mu_data,
                        ) as resp:
                            payload = await resp.json(content_type=None)
                frag_html = str((payload or {}).get("html") or "")
                for m_link in re.finditer(
                    r'href="(https?://(?:www\.)?megaup\.(?:net|to)/[A-Za-z0-9]+/([^"?#]+))"',
                    frag_html,
                    re.IGNORECASE,
                ):
                    f_url = html_lib.unescape(m_link.group(1))
                    f_name = unquote(m_link.group(2))
                    if f_url not in {it.url for it in items}:
                        items.append(HostFolderItem(name=f_name, size=0, url=f_url, rel_path=f_name))
            except Exception as exc:
                logger.debug("MegaUp folder ajax fallback HTML en %s: %s", url[:60], exc)
        if not items:
            for m_link in re.finditer(
                r'href="(https?://(?:www\.)?megaup\.(?:net|to)/[A-Za-z0-9]{4,}/([^"?#]+))"',
                html,
                re.IGNORECASE,
            ):
                f_url = html_lib.unescape(m_link.group(1))
                if "/folder/" in f_url.lower():
                    continue
                f_name = unquote(m_link.group(2))
                if f_url not in {it.url for it in items}:
                    items.append(HostFolderItem(name=f_name, size=0, url=f_url, rel_path=f_name))
        if items:
            m_title = re.search(r"<title>([^<]+)</title>", html, re.IGNORECASE)
            title = html_lib.unescape(m_title.group(1)).split("-")[0].strip() if m_title else "MegaUp Folder"
            return HostFolder(host="megaup", title=title or "MegaUp Folder", items=items)
    if host == "mediafire" and "/folder/" in (urlparse(url).path or "").lower():
        m_mf = re.search(r"/folder/([A-Za-z0-9]{8,24})", urlparse(url).path or "", re.IGNORECASE)
        if m_mf:
            root_fk = m_mf.group(1)
            folder_title = f"MediaFire {root_fk}"
            with contextlib.suppress(Exception):
                _, itxt, _, _ = await _http_get_text(
                    f"https://www.mediafire.com/api/1.5/folder/get_info.php?folder_key={quote(root_fk)}&response_format=json"
                )
                ip = json.loads(itxt or "{}")
                fn = str((((ip.get("response") or {}).get("folder_info") or {}).get("name")) or "").strip()
                if fn:
                    folder_title = fn
            items: list[HostFolderItem] = []
            pending: list[tuple[str, str]] = [(root_fk, "")]
            calls = 0
            while pending and calls < 15:
                fk, prefix = pending.pop(0)
                calls += 1
                _, ftxt, _, _ = await _http_get_text(
                    f"https://www.mediafire.com/api/1.5/folder/get_content.php?folder_key={quote(fk)}&content_type=files&chunk=1&response_format=json"
                )
                try:
                    fp = json.loads(ftxt or "{}")
                except ValueError:
                    fp = {}
                fc = ((fp.get("response") or {}).get("folder_content") or {}) if isinstance(fp, dict) else {}
                for fobj in (fc.get("files") or []):
                    if not isinstance(fobj, dict):
                        continue
                    fname = str(fobj.get("filename") or "").strip()
                    qk = str(fobj.get("quickkey") or "").strip()
                    links = fobj.get("links") if isinstance(fobj.get("links"), dict) else {}
                    dl_page = str(links.get("normal_download") or (f"https://www.mediafire.com/file/{qk}/file" if qk else ""))
                    if fname and dl_page:
                        sz = int(fobj.get("size") or 0) if str(fobj.get("size") or "").isdigit() else 0
                        items.append(HostFolderItem(name=fname, size=sz, url=dl_page, rel_path=f"{prefix}{fname}"))
                if calls < 15:
                    calls += 1
                    _, stxt, _, _ = await _http_get_text(
                        f"https://www.mediafire.com/api/1.5/folder/get_content.php?folder_key={quote(fk)}&content_type=folders&chunk=1&response_format=json"
                    )
                    try:
                        sp = json.loads(stxt or "{}")
                    except ValueError:
                        sp = {}
                    sc = ((sp.get("response") or {}).get("folder_content") or {}) if isinstance(sp, dict) else {}
                    for sf in (sc.get("folders") or []):
                        if isinstance(sf, dict) and sf.get("folderkey"):
                            sname = str(sf.get("name") or sf["folderkey"]).strip()
                            pending.append((str(sf["folderkey"]), f"{prefix}{sname}/"))
            if items:
                return HostFolder(host="mediafire", title=folder_title, items=items)
    if host == "pixeldrain" and "/l/" in (urlparse(url).path or "").lower():
        m_pd = re.search(r"/l/([A-Za-z0-9]+)", urlparse(url).path or "")
        if m_pd:
            lid = m_pd.group(1)
            _, txt, _, _ = await _http_get_text(f"https://pixeldrain.com/api/list/{lid}")
            try:
                data = json.loads(txt or "{}")
            except ValueError:
                data = {}
            files = data.get("files") if isinstance(data, dict) else None
            if isinstance(files, list) and len(files) > 1:
                return HostFolder(
                    host="pixeldrain",
                    title=str(data.get("title") or f"Pixeldrain {lid}"),
                    items=[
                        HostFolderItem(
                            name=str(f.get("name") or f"file_{f.get('id')}"),
                            size=int(f.get("size") or 0),
                            url=f"https://pixeldrain.com/u/{f.get('id')}",
                            rel_path=str(f.get("name") or f"file_{f.get('id')}"),
                        )
                        for f in files
                        if isinstance(f, dict) and f.get("id")
                    ],
                )
    if host == "terabox":
        try:
            title, files = await _fetch_terabox_list(url)
            if len(files) > 1:
                return HostFolder(
                    host="terabox",
                    title=title,
                    items=[
                        HostFolderItem(
                            name=str(f.get("server_filename") or "terabox_file"),
                            size=int(f.get("size") or 0),
                            url=str(f["dlink"]),
                            rel_path=str(f.get("path") or f.get("server_filename") or "").lstrip("/"),
                        )
                        for f in files
                    ],
                )
        except Exception as exc:
            logger.warning("No se pudo listar carpeta TeraBox (%s): %s", url.split("?", 1)[0][:80], exc)
    if host == "yandex":
        st, txt, _, _ = await _http_get_text(
            f"https://cloud-api.yandex.net/v1/disk/public/resources?public_key={quote(url, safe='')}&limit=200"
        )
        if st < 400:
            try:
                data = json.loads(txt or "{}")
            except ValueError:
                data = {}
            if isinstance(data, dict) and data.get("type") == "dir":
                emb = ((data.get("_embedded") or {}).get("items") or []) if isinstance(data.get("_embedded"), dict) else []
                items = [
                    HostFolderItem(
                        name=str(it.get("name") or "yandex_file"),
                        size=int(it.get("size") or 0),
                        url=str(it.get("file") or ""),
                        rel_path=str(it.get("name") or "yandex_file"),
                    )
                    for it in emb
                    if isinstance(it, dict) and it.get("type") == "file" and it.get("file")
                ]
                if len(items) > 1:
                    return HostFolder(host="yandex", title=str(data.get("name") or "Yandex Disk"), items=items)
    if host == "archive" and "/details/" in (urlparse(url).path or ""):
        m_ia = re.search(r"/details/([^/?#]+)", urlparse(url).path or "")
        if m_ia:
            item_id = m_ia.group(1)
            st, txt, _, _ = await _http_get_text(f"https://archive.org/metadata/{quote(item_id)}")
            if st < 400:
                try:
                    meta = json.loads(txt or "{}")
                except ValueError:
                    meta = {}
                files = meta.get("files") if isinstance(meta, dict) else None
                if isinstance(files, list):
                    ranked = _archive_best_files(item_id, files)
                    if len(ranked) > 1:
                        return HostFolder(
                            host="archive",
                            title=str(((meta.get("metadata") or {}) if isinstance(meta.get("metadata"), dict) else {}).get("title") or item_id),
                            items=[HostFolderItem(name=n, size=sz, url=u, rel_path=n) for n, sz, u in ranked],
                        )
    if host == "swisstransfer":
        try:
            dl_host, tid, files = await _fetch_swisstransfer_items(url)
            if len(files) > 1:
                return HostFolder(
                    host="swisstransfer",
                    title=f"SwissTransfer {tid[:8]}",
                    items=[
                        HostFolderItem(
                            name=str(f.get("fileName") or f"file_{f['UUID']}"),
                            size=int(f.get("fileSizeInBytes") or 0),
                            url=f"https://{dl_host}/api/download/{tid}/{f['UUID']}",
                            rel_path=str(f.get("fileName") or f"file_{f['UUID']}"),
                        )
                        for f in files
                    ],
                )
        except Exception as exc:
            logger.warning("No se pudo listar carpeta SwissTransfer (%s): %s", url.split("?", 1)[0][:80], exc)
    if host == "filebin":
        segs = [s for s in (urlparse(url).path or "").split("/") if s]
        if len(segs) == 1:
            bin_id = segs[0]
            st, html, _, _ = await _http_get_text(url)
            if st < 400:
                seen_fb: set[str] = set()
                fb_items: list[HostFolderItem] = []
                for m_fb in re.finditer(rf'href=["\'](?:https?://filebin\.net)?(/{re.escape(bin_id)}/[^"\'?#]+)["\']', html, re.IGNORECASE):
                    full_u = f"https://filebin.net{m_fb.group(1)}"
                    if full_u not in seen_fb and not full_u.endswith(("/archive", "/zip", "/tar")):
                        seen_fb.add(full_u)
                        fn = unquote(full_u.rsplit("/", 1)[-1])
                        fb_items.append(HostFolderItem(name=fn, size=0, url=full_u, rel_path=fn))
                if len(fb_items) > 1:
                    return HostFolder(host="filebin", title=f"Filebin {bin_id}", items=fb_items)
    if host == "filemail":
        try:
            title, files = await _fetch_filemail_items(url)
            if len(files) > 1:
                return HostFolder(
                    host="filemail",
                    title=title,
                    items=[
                        HostFolderItem(
                            name=str(f.get("name") or f.get("filename") or "filemail_file"),
                            size=int(f.get("size") or 0),
                            url=str(f.get("downloadurl") or f.get("url")),
                            rel_path=str(f.get("name") or f.get("filename") or "filemail_file"),
                        )
                        for f in files
                    ],
                )
        except Exception as exc:
            logger.warning("No se pudo listar carpeta Filemail (%s): %s", url.split("?", 1)[0][:80], exc)
    if host == "filesfm":
        st, html, _, _ = await _http_get_text(url)
        if st < 400 and html:
            seen_fm: set[str] = set()
            fm_items: list[HostFolderItem] = []
            for m_fm in re.finditer(r'href=["\'](https?://files\.fm/down\.php\?i=([A-Za-z0-9_-]+)[^"\']*)["\']', html, re.IGNORECASE):
                du = html_lib.unescape(m_fm.group(1))
                fid = m_fm.group(2)
                if fid not in seen_fm:
                    seen_fm.add(fid)
                    fm_items.append(HostFolderItem(name=f"filesfm_{fid}", size=0, url=du, rel_path=f"filesfm_{fid}"))
            if len(fm_items) > 1:
                return HostFolder(host="filesfm", title="Files.fm", items=fm_items)
    return None


_HOST_COOLDOWN_SEC: float = 90.0
_HOST_FAIL_THRESHOLD: int = 3
_HOST_HEALTH: dict[str, dict[str, Any]] = {}


def record_host_result(host: str, ok: bool, reason: str = "") -> None:
    """Registra éxito o fallo consecutivo de un servidor para enfriamiento adaptativo."""
    key = (host or "").strip().lower()
    if not key:
        return
    now = time.monotonic()
    entry = _HOST_HEALTH.setdefault(
        key,
        {"failures": 0, "cooldown_until": 0.0, "last_error": "", "successes": 0},
    )
    if ok:
        entry["failures"] = 0
        entry["cooldown_until"] = 0.0
        entry["last_error"] = ""
        entry["successes"] = int(entry.get("successes", 0)) + 1
    else:
        fails = int(entry.get("failures", 0)) + 1
        entry["failures"] = fails
        entry["last_error"] = (reason or "")[:120]
        if fails >= _HOST_FAIL_THRESHOLD:
            entry["cooldown_until"] = now + _HOST_COOLDOWN_SEC


def is_host_cooling_down(host: str) -> tuple[bool, float]:
    key = (host or "").strip().lower()
    entry = _HOST_HEALTH.get(key)
    if not entry:
        return False, 0.0
    rem = float(entry.get("cooldown_until", 0.0)) - time.monotonic()
    if rem <= 0.0:
        return False, 0.0
    return True, rem


def sort_urls_by_host_health(urls: list[str]) -> list[str]:
    """Mueve URLs de hosts en cooldown temporal al final manteniendo el orden de prioridad."""
    healthy: list[str] = []
    cooling: list[str] = []
    for u in urls:
        fhost = identify_file_host(u) or ""
        if fhost and is_host_cooling_down(fhost)[0]:
            cooling.append(u)
        else:
            healthy.append(u)
    return healthy + cooling


def get_host_health_snapshot() -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    snap: dict[str, dict[str, Any]] = {}
    for host, info in sorted(_HOST_HEALTH.items()):
        rem = max(0.0, float(info.get("cooldown_until", 0.0)) - now)
        snap[host] = {
            "failures": int(info.get("failures", 0)),
            "successes": int(info.get("successes", 0)),
            "cooldown_remaining_sec": round(rem, 1),
            "last_error": str(info.get("last_error", "")),
        }
    return snap


async def resolve_host_link(url: str) -> ExtractedHostLink | None:
    """Resuelve un enlace de host soportado a su URL directa de descarga."""
    host = identify_file_host(url)
    if not host:
        return None
    try:
        if host == "mediafire":
            res = await _extract_mediafire(url)
        elif host == "pixeldrain":
            res = await _extract_pixeldrain(url)
        elif host == "gofile":
            res = await _extract_gofile(url)
        elif host == "buzzheavier":
            res = await _extract_buzzheavier(url)
        elif host == "gdrive":
            res = await _extract_gdrive(url)
        elif host == "dropbox":
            res = await _extract_dropbox(url)
        elif host == "krakenfiles":
            res = await _extract_krakenfiles(url)
        elif host == "1fichier":
            res = await _extract_1fichier(url)
        elif host == "transfer":
            res = await _extract_transfer_it(url)
        elif host == "videoapp":
            res = await _extract_videoapp(url)
        elif host == "megaup":
            res = await _extract_megaup(url)
        elif host == "bunkr":
            res = await _extract_bunkr(url)
        elif host == "mega":
            res = await _extract_mega(url)
        elif host == "vikingfile":
            res = await _extract_vikingfile(url)
        elif host == "datanodes":
            res = await _extract_datanodes(url)
        elif host == "qiwi":
            res = await _extract_qiwi(url)
        elif host == "terabox":
            res = await _extract_terabox(url)
        elif host == "yandex":
            res = await _extract_yandex(url)
        elif host == "archive":
            res = await _extract_archive(url)
        elif host in {
            "sendcm",
            "hexload",
            "usersdrive",
            "uploady",
            "desiupload",
            "bowfile",
            "sharemods",
            "uploadrar",
            "dailyuploads",
            "dropdownload",
            "devuploads",
            "racaty",
            "douploads",
            "fileupload",
            "upfiles",
        }:
            res = await _extract_xfss_host(url, host)
        elif host == "workupload":
            res = await _extract_workupload(url)
        elif host == "modsfire":
            res = await _extract_modsfire(url)
        elif host == "akirabox":
            res = await _extract_simple_or_browser_host(
                url, "akirabox", cdn_patterns=(r'href=["\'](https?://[^"\']*akirabox[^"\']+/download[^"\']*)["\']',)
            )
        elif host == "ranoz":
            res = await _extract_simple_or_browser_host(
                url, "ranoz", cdn_patterns=(r'(?:href|src)=["\'](https?://st\d*\.ranoz\.gg/[^"\']+)["\']',)
            )
        elif host == "rootz":
            res = await _extract_rootz(url)
        elif host == "1cloudfile":
            res = await _extract_simple_or_browser_host(
                url, "1cloudfile", cdn_patterns=(r'href=["\'](https?://[^"\']*1cloudfile\.com/[^"\']+/download[^"\']*)["\']',)
            )
        elif host == "swisstransfer":
            res = await _extract_swisstransfer(url)
        elif host == "wetransfer":
            res = await _extract_wetransfer(url)
        elif host == "filemail":
            res = await _extract_filemail(url)
        elif host == "filesfm":
            res = await _extract_filesfm(url)
        elif host == "fileditch":
            res = await _extract_fileditch(url)
        elif host == "fireload":
            res = await _extract_fireload(url)
        elif host == "sendspace":
            res = await _extract_sendspace(url)
        elif host == "filetransfer":
            res = await _extract_simple_or_browser_host(url, "filetransfer")
        elif host == "fastupload":
            res = await _extract_simple_or_browser_host(url, "fastupload")
        elif host == "ufile":
            res = await _extract_simple_or_browser_host(
                url, "ufile", cdn_patterns=(r'href=["\'](https?://[^"\']*(?:ufile|uploadfiles)\.io/[^"\']*download[^"\']*)["\']',)
            )
        elif host == "gigafile":
            res = await _extract_gigafile(url)
        elif host == "onedrive":
            res = await _extract_onedrive(url)
        elif host == "sourceforge":
            res = await _extract_sourceforge(url)
        elif host == "huggingface":
            res = await _extract_huggingface(url)
        elif host == "directbin":
            res = await _extract_direct_binary_host(url, "directbin")
        elif host == "uploadhaven":
            res = await _extract_simple_or_browser_host(url, "uploadhaven")
        elif host == "catbox":
            res = await _extract_catbox(url)
        elif host == "tmpfiles":
            res = await _extract_tmpfiles(url)
        elif host == "filebin":
            res = await _extract_filebin(url)
        elif host in {
            "streamtape",
            "mixdrop",
            "voe",
            "filemoon",
            "doodstream",
            "streamwish",
            "vidhide",
            "vidoza",
            "lulustream",
        }:
            res = await _extract_video_embed_host(url, host)
        else:
            res = await _extract_generic_host(url, host)
        record_host_result(host, True)
        return res
    except Exception as exc:
        record_host_result(host, False, str(exc))
        raise


