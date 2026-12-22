"""Comprobación temporal e independiente de un puerto TCP/HTTP secundario (ej. 30035).

Uso seguro (no modifica SERVER_PORT ni el bot en 30034, no sirve archivos del disco):
    python3 check_port.py
    python3 check_port.py --port 30035 --public-ip 51.159.110.250 --duration 120
    python3 check_port.py --port 30035 --exit-after-self-test
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _make_handler(port: int, hits: list[dict[str, object]], lock: threading.Lock):
    payload = f"HydroCompress port {port} OK\n".encode("utf-8")

    class _ProbeHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            safe_path = self.path.split("?", 1)[0].split("#", 1)[0]
            client_ip = str(self.client_address[0])
            with lock:
                hits.append({
                    "ts": int(time.time()),
                    "client_ip": client_ip,
                    "path": safe_path,
                })
            print(f"[HIT] {client_ip} GET {safe_path}", flush=True)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _fmt: str, *_args: object) -> None:
            return None

    return _ProbeHandler


def _http_probe(url: str, timeout: float = 5.0) -> dict[str, object]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(200).decode("utf-8", errors="replace").strip()
            return {"ok": resp.status == 200, "status": resp.status, "body": body}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": f"HTTPError: {exc.reason}"}
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return {"ok": False, "status": 0, "error": f"{type(exc).__name__}: {exc}"}


def run_probe(
    *,
    host: str = "0.0.0.0",
    port: int = 30035,
    public_ip: str = "",
    duration_sec: int = 120,
    exit_after_self_test: bool = False,
    allow_primary: bool = False,
    stop_event: threading.Event | None = None,
) -> dict[str, object]:
    if not (1 <= port <= 65535):
        raise ValueError(f"Puerto inválido: {port}")

    protected_ports = {30034}
    env_srv_port = os.getenv("SERVER_PORT", "").strip()
    if env_srv_port.isdigit():
        protected_ports.add(int(env_srv_port))
    if port in protected_ports and not allow_primary:
        return {
            "ok": False,
            "port": port,
            "error": f"Puerto {port} protegido (puerto principal/SERVER_PORT). Usa otro puerto.",
        }

    hits: list[dict[str, object]] = []
    lock = threading.Lock()
    handler_cls = _make_handler(port, hits, lock)
    report: dict[str, object] = {
        "ok": False,
        "host": host,
        "port": port,
        "bind_ok": False,
        "loopback_test": None,
        "public_self_test": None,
        "external_hits": 0,
    }

    try:
        server = ThreadingHTTPServer((host, port), handler_cls)
    except OSError as exc:
        print(f"[ERROR] No se pudo enlazar {host}:{port}: {exc}", flush=True)
        report["error"] = f"{type(exc).__name__}: {exc}"
        return report

    actual_port = int(server.server_address[1])
    report["port"] = actual_port
    report["bind_ok"] = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        print(
            f"[LISTO] Escuchando temporalmente en {host}:{actual_port} (sin servir archivos)",
            flush=True,
        )
        loop_res = _http_probe(f"http://127.0.0.1:{actual_port}/", timeout=5.0)
        report["loopback_test"] = loop_res
        print(f"[LOCAL] 127.0.0.1:{actual_port} -> {json.dumps(loop_res, ensure_ascii=False)}", flush=True)

        if public_ip:
            clean_ip = public_ip.strip().split("/", 1)[0].split("?", 1)[0]
            pub_res = _http_probe(f"http://{clean_ip}:{actual_port}/", timeout=5.0)
            report["public_self_test"] = pub_res
            print(f"[PUBLICO] {clean_ip}:{actual_port} -> {json.dumps(pub_res, ensure_ascii=False)}", flush=True)

        if not exit_after_self_test:
            if duration_sec > 0:
                print(
                    f"[ESPERA] Manteniendo abierto {duration_sec}s para prueba externa (Ctrl+C para salir)...",
                    flush=True,
                )
                deadline = time.monotonic() + duration_sec
                while time.monotonic() < deadline:
                    if stop_event is not None and stop_event.is_set():
                        break
                    time.sleep(0.25)
            else:
                print("[ESPERA] Manteniendo abierto hasta Ctrl+C...", flush=True)
                while True:
                    if stop_event is not None and stop_event.is_set():
                        break
                    time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[DETENIDO] Prueba detenida por el usuario.", flush=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    with lock:
        ext_hits = [h for h in hits if h["client_ip"] not in {"127.0.0.1", "::1"}]
        if public_ip:
            clean_ip = public_ip.strip().split("/", 1)[0].split("?", 1)[0]
            ext_hits = [h for h in ext_hits if h["client_ip"] != clean_ip or len(hits) > 2]
        report["external_hits"] = len(ext_hits)
        report["total_hits"] = len(hits)

    report["ok"] = bool(report["bind_ok"] and isinstance(report["loopback_test"], dict) and report["loopback_test"].get("ok"))
    print(f"[RESUMEN] {json.dumps(report, ensure_ascii=False)}", flush=True)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Prueba temporal y segura de un puerto secundario.")
    parser.add_argument("--host", default="0.0.0.0", help="Interfaz de escucha (por defecto: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=30035, help="Puerto secundario a probar (por defecto: 30035).")
    parser.add_argument("--public-ip", default="", help="IP pública opcional para autoprueba (ej. 51.159.110.250).")
    parser.add_argument("--duration", type=int, default=120, help="Segundos abierta para prueba externa (0 = hasta Ctrl+C).")
    parser.add_argument("--exit-after-self-test", action="store_true", help="Salir inmediatamente tras la autoprueba local/pública.")
    parser.add_argument("--allow-primary", action="store_true", help="Desactivar protección de 30034/SERVER_PORT (no recomendado).")
    args = parser.parse_args()

    try:
        res = run_probe(
            host=args.host,
            port=args.port,
            public_ip=args.public_ip,
            duration_sec=args.duration,
            exit_after_self_test=args.exit_after_self_test,
            allow_primary=args.allow_primary,
        )
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr, flush=True)
        return 2
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
