"""本机 HTTP 接口（只监听 127.0.0.1）：

- GET  /healthz           健康检查
- POST /pb/<命令>         worker 的 pb 命令，头 X-PB-Token
- POST /hook/<来源>       CLI 回调（claude hook、codex notify），恒返回 204
- POST /admin/<操作>      本机管理操作（命令行调试接单等；拒绝带 Origin 的浏览器请求）
- GET  /                  后台页面（注入本进程的后台令牌）
- GET  /static/<文件>     后台页面的静态文件（只读 web 目录）
- GET  /api/<名>?<查询>   后台各页数据（JSON；返回字符串时按 CSV）
- POST /api/<名>          后台写操作，头 X-Admin-Token
页面和 /api 只接受 Host 为 127.0.0.1 或 localhost 的请求（防 DNS 重绑定）。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)


def start_http_server(port: int, *, snapshot: Callable[[], dict],
                      pb: Callable[[str, str, dict], tuple[int, dict]] | None = None,
                      hook: Callable[[str, dict], None] | None = None,
                      admin: Callable[[str, dict], tuple[int, dict]] | None = None,
                      api_get: Callable[[str, dict], tuple[int, dict | str]] | None = None,
                      api_post: Callable[[str, dict], tuple[int, dict]] | None = None,
                      admin_token: str = "", page: Path | None = None,
                      static: Path | None = None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _local_host(self) -> bool:
            port = self.server.server_address[1]
            return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _raw(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")  # 不许别的网站把后台套进框里诱导点击
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _get_admin(self, path: str, query: str) -> None:
            if not self._local_host():
                self._json(403, {"error": "forbidden"})
            elif path == "/" and page is not None:
                html = page.read_text().replace("{{TOKEN}}", admin_token)
                self._raw(200, html.encode(), "text/html; charset=utf-8")
            elif (path.startswith("/static/") or path == "/favicon.ico") and static is not None:
                root = static.resolve()  # /favicon.ico：浏览器不看 <link> 时默认来取的地址
                f = (root / path.removeprefix("/static/").lstrip("/")).resolve()
                if root not in f.parents or not f.is_file():
                    self.send_error(404)
                    return
                ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                self._raw(200, f.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith(("text/", "application/javascript")) else ""))
            elif path.startswith("/api/") and api_get is not None:
                q = {k: v[-1] for k, v in urllib.parse.parse_qs(query).items()}
                try:
                    code, data = api_get(path[5:], q)
                except Exception as e:
                    log.exception("api %s 出错", path)
                    code, data = 500, {"error": str(e)}
                if isinstance(data, tuple):   # (字节, 类型)：演练场里的附件原件
                    self._raw(code, data[0], data[1])
                elif isinstance(data, str):
                    self._raw(code, data.encode("utf-8-sig"), "text/csv; charset=utf-8")
                else:
                    self._json(code, data)
            else:
                self.send_error(404)

        def _json(self, code: int, data: dict | None) -> None:
            body = b"" if data is None else json.dumps(data, ensure_ascii=False).encode()
            self.send_response(code)
            if data is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:  # noqa: N802
            path, _, query = self.path.partition("?")
            path = urllib.parse.unquote(path)
            if path != "/healthz":
                self._get_admin(path, query)
                return
            data = snapshot()
            self._json(200 if data.get("live") else 503, data)

        def do_POST(self) -> None:  # noqa: N802
            if self.path.startswith("/pb/") and pb is not None:
                try:
                    code, data = pb(self.path[4:], self.headers.get("X-PB-Token") or "", self._body())
                except Exception as e:  # 不把异常抛给 worker 的终端
                    log.exception("pb %s 出错", self.path)
                    code, data = 500, {"error": str(e)}
                self._json(code, data)
            elif self.path.startswith("/hook/") and hook is not None:
                try:
                    hook(self.path[6:], self._body())
                except Exception:
                    log.exception("hook %s 出错", self.path)
                self._json(204, None)
            elif self.path.startswith("/api/") and api_post is not None:
                if not self._local_host() or not admin_token or self.headers.get("X-Admin-Token") != admin_token:
                    self._json(403, {"error": "forbidden"})
                    return
                try:
                    code, data = api_post(self.path[5:].partition("?")[0], self._body())
                except Exception as e:
                    log.exception("api %s 出错", self.path)
                    code, data = 500, {"error": str(e)}
                self._json(code, data)
            elif self.path.startswith("/admin/") and admin is not None:
                if self.headers.get("Origin") or not self.headers.get("Content-Type", "").startswith("application/json"):
                    self._json(403, {"error": "forbidden"})  # 挡住浏览器页面发来的跨站请求
                    return
                try:
                    code, data = admin(self.path[7:], self._body())
                except Exception as e:
                    log.exception("admin %s 出错", self.path)
                    code, data = 500, {"error": str(e)}
                self._json(code, data)
            else:
                self.send_error(404)

        def log_message(self, *args) -> None:
            pass

    class Server(ThreadingHTTPServer):
        request_queue_size = 128  # 默认只排 5 个；浏览器开页面时并发取静态文件，多出来的连接会被 macOS 直接重置

    server = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    return server
