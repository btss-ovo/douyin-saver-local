from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from douyin_core import APP_LABEL, APP_VERSION, DouyinCore, EngineError


APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "style-src 'self'; "
        "script-src 'self'; "
        "connect-src 'self'; "
        "font-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def make_handler(core: DouyinCore, port: int) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "DouyinSaver/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # The tool is for personal desktop use; keep the console calm and readable.
            return

        def _common_headers(self) -> None:
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)

        def send_bytes(
            self,
            data: bytes,
            content_type: str,
            *,
            status: int = HTTPStatus.OK,
            cache: str = "no-store",
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self._common_headers()
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_bytes(body, "application/json; charset=utf-8", status=status)

        def send_error_json(self, error: EngineError, status: int = HTTPStatus.BAD_REQUEST) -> None:
            self.send_json({"ok": False, "error": error.as_dict()}, status=status)

        def _check_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            try:
                parsed = urllib.parse.urlsplit(origin)
            except ValueError:
                return False
            return (
                parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost"}
                and parsed.port == port
            )

        def _read_json(self) -> dict[str, Any]:
            if not self._check_origin():
                raise EngineError("BAD_ORIGIN", "已拒绝来自其他网页的请求。", "请从工具自己的页面操作。")
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise EngineError("BAD_CONTENT_TYPE", "请求格式不正确。")
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError as exc:
                raise EngineError("BAD_REQUEST", "请求长度不正确。") from exc
            if length <= 0 or length > 128 * 1024:
                raise EngineError("BAD_REQUEST", "请求内容为空或过大。")
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise EngineError("BAD_JSON", "提交的数据不是有效的 JSON。") from exc
            if not isinstance(payload, dict):
                raise EngineError("BAD_REQUEST", "提交的数据格式不正确。")
            return payload

        def _serve_static(self, path: str) -> bool:
            item = STATIC_FILES.get(path)
            if not item:
                return False
            filename, content_type = item
            file_path = WEB_DIR / filename
            try:
                data = file_path.read_bytes()
            except OSError:
                self.send_json(
                    {"ok": False, "error": {"code": "STATIC_MISSING", "message": "网页文件缺失，请确认工具文件夹完整。"}},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return True
            self.send_bytes(data, content_type, cache="no-cache")
            return True

        def do_GET(self) -> None:
            try:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if path in STATIC_FILES:
                    self._serve_static(path)
                    return
                if path == "/api/health":
                    self.send_json({
                        "ok": True,
                        "app": APP_LABEL,
                        "app_version": APP_VERSION,
                        "engine_version": core.engine_version,
                    })
                    return
                if path == "/api/config":
                    self.send_json({"ok": True, **core.config()})
                    return
                if path == "/api/history":
                    self.send_json({"ok": True, "items": core.get_history()})
                    return
                if path.startswith("/api/cover/"):
                    token = path[len("/api/cover/"):]
                    if not token or "/" in token:
                        raise EngineError("COVER_NOT_FOUND", "没有找到这张封面。")
                    data, content_type = core.fetch_cover(token)
                    self.send_bytes(data, content_type, cache="private, max-age=300")
                    return
                if path.startswith("/api/job/"):
                    job_id = path[len("/api/job/"):]
                    if not job_id or "/" in job_id:
                        raise EngineError("JOB_NOT_FOUND", "找不到这个下载任务。")
                    self.send_json({"ok": True, "job": core.get_job(job_id)})
                    return
                self.send_json(
                    {"ok": False, "error": {"code": "NOT_FOUND", "message": "没有这个页面。"}},
                    status=HTTPStatus.NOT_FOUND,
                )
            except EngineError as exc:
                status = HTTPStatus.NOT_FOUND if exc.code in {"COVER_NOT_FOUND", "COVER_EXPIRED", "JOB_NOT_FOUND"} else HTTPStatus.BAD_REQUEST
                self.send_error_json(exc, status=status)
            except Exception as exc:
                self.send_json(
                    {
                        "ok": False,
                        "error": {
                            "code": "SERVER_ERROR",
                            "message": "本机服务遇到了意外错误。",
                            "hint": "请关闭启动窗口后重新打开工具。",
                            "detail": f"{type(exc).__name__}: {exc}",
                        },
                    },
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )

        def do_POST(self) -> None:
            try:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                payload = self._read_json()
                if path == "/api/inspect":
                    data = core.inspect(payload.get("input", ""), payload.get("browser", ""))
                    self.send_json({"ok": True, **data})
                    return
                if path == "/api/download":
                    data = core.start_download(
                        payload.get("inspect_token", ""),
                        payload.get("quality", "q0"),
                        payload.get("output_dir", ""),
                    )
                    self.send_json({"ok": True, **data})
                    return
                if path.startswith("/api/job/") and path.endswith("/cancel"):
                    job_id = path[len("/api/job/"):-len("/cancel")]
                    if not job_id or "/" in job_id:
                        raise EngineError("JOB_NOT_FOUND", "找不到这个下载任务。")
                    self.send_json({"ok": True, **core.cancel_job(job_id)})
                    return
                if path == "/api/open":
                    data = core.open_record(str(payload.get("id") or ""), str(payload.get("kind") or ""))
                    self.send_json({"ok": True, **data})
                    return
                if path == "/api/history/clear":
                    self.send_json({"ok": True, **core.clear_history()})
                    return
                if path == "/api/update":
                    self.send_json({"ok": True, **core.update_engine()})
                    return
                if path == "/api/open-browser":
                    self.send_json({"ok": True, **core.open_dedicated_browser()})
                    return
                self.send_json(
                    {"ok": False, "error": {"code": "NOT_FOUND", "message": "没有这个接口。"}},
                    status=HTTPStatus.NOT_FOUND,
                )
            except EngineError as exc:
                status = HTTPStatus.BAD_REQUEST
                if exc.code in {"BAD_ORIGIN", "BAD_CONTENT_TYPE"}:
                    status = HTTPStatus.FORBIDDEN
                self.send_error_json(exc, status=status)
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                self.send_json(
                    {
                        "ok": False,
                        "error": {
                            "code": "SERVER_ERROR",
                            "message": "本机服务遇到了意外错误。",
                            "hint": "请关闭启动窗口后重新打开工具。",
                            "detail": f"{type(exc).__name__}: {exc}",
                        },
                    },
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )

    return Handler


def _health_check(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.6) as response:
            data = json.load(response)
        return isinstance(data, dict) and data.get("app") == APP_LABEL and data.get("ok") is True
    except Exception:
        return False


def _open_browser_later(url: str) -> None:
    time.sleep(0.35)
    try:
        webbrowser.open(url, new=2)
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    args, _ = parser.parse_known_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    ports = [args.port] if args.port else list(range(8765, 8786))
    chosen_port: int | None = None
    core = DouyinCore(APP_DIR)
    for port in ports:
        if _health_check(port):
            url = f"http://127.0.0.1:{port}/"
            print(f"抖存已经在运行：{url}")
            if not args.no_browser:
                webbrowser.open(url, new=2)
            return 0
        try:
            server = QuietThreadingHTTPServer(("127.0.0.1", port), make_handler(core, port))
        except OSError:
            continue
        chosen_port = port
        break
    if chosen_port is None:
        print("启动失败：本机 8765–8785 端口都被占用。请关闭其他程序后再试。")
        return 1

    url = f"http://127.0.0.1:{chosen_port}/"
    print()
    print("  抖存 · 本地抖音视频保存工具")
    print("  ─────────────────────────────────────")
    print(f"  网页地址：{url}")
    print(f"  解析引擎：yt-dlp {core.engine_version}")
    print("  运行方式：只在本机运行，不上传链接或视频")
    print("  停止工具：关闭这个窗口，或按 Ctrl+C")
    print()
    if not args.no_browser:
        threading.Thread(target=_open_browser_later, args=(url,), daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n已停止抖存。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
