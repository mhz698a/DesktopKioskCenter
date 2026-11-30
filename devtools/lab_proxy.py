"""Proxy HTTP local controlable para simular una partición entre centros."""
from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LabProxy:
    """Reenvía las solicitudes de la réplica al principal o devuelve HTTP 503."""

    def __init__(self, port: int, upstream_host: str, upstream_port: int, bind_host: str = "127.0.0.1"):
        self.port = int(port)
        self.bind_host = str(bind_host)
        self.upstream_host = str(upstream_host)
        self.upstream_port = int(upstream_port)
        self.enabled = True
        self._lock = threading.RLock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format, *_args):
                return

            def _respond_json(self, status: int, message: str):
                body = json.dumps({"ok": False, "message": message}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _forward(self):
                with owner._lock:
                    enabled = owner.enabled
                    host = owner.upstream_host
                    port = owner.upstream_port
                if not enabled:
                    self._respond_json(503, "El enlace entre centros está interrumpido por DevTools.")
                    return

                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length else None
                headers = {
                    key: value for key, value in self.headers.items()
                    if key.lower() not in {"host", "connection", "content-length", "transfer-encoding"}
                }
                connection = http.client.HTTPConnection(host, port, timeout=8)
                try:
                    connection.request(self.command, self.path, body=body, headers=headers)
                    response = connection.getresponse()
                    payload = response.read()
                    self.send_response(response.status, response.reason)
                    for key, value in response.getheaders():
                        if key.lower() not in {"connection", "content-length", "transfer-encoding", "keep-alive"}:
                            self.send_header(key, value)
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if payload:
                        self.wfile.write(payload)
                except (OSError, http.client.HTTPException) as exc:
                    self._respond_json(502, f"No se pudo alcanzar el centro principal: {exc}")
                finally:
                    connection.close()

            do_GET = _forward
            do_POST = _forward
            do_PUT = _forward
            do_DELETE = _forward
            do_PATCH = _forward

        self._server = _ProxyServer((self.bind_host, self.port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="DesktopKioskCenter-LabProxy",
            daemon=True,
        )
        self._thread.start()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.enabled = bool(enabled)

    def set_target(self, host: str, port: int) -> None:
        with self._lock:
            self.upstream_host = str(host)
            self.upstream_port = int(port)

    def stop(self) -> None:
        server = getattr(self, "_server", None)
        if server is None:
            return
        server.shutdown()
        server.server_close()
        self._thread.join(timeout=2)
        self._server = None
