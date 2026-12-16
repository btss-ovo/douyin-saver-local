from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class BrowserExtractError(Exception):
    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_page(port: int, timeout: float) -> dict[str, Any] | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1) as response:
                targets = json.load(response)
            for item in targets:
                if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl"):
                    return item
        except (OSError, ValueError, urllib.error.URLError):
            pass
        time.sleep(0.2)
    return None


class _CDP:
    def __init__(self, ws_url: str):
        try:
            import websocket
        except ImportError as exc:
            raise BrowserExtractError(
                "BROWSER_MODULE_MISSING",
                "本机浏览器解析组件缺失。",
                str(exc),
            ) from exc
        self._websocket = websocket
        self.ws = websocket.create_connection(
            ws_url,
            timeout=12,
            suppress_origin=True,
            enable_multithread=False,
        )
        self.next_id = 0

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 12) -> dict[str, Any]:
        self.next_id += 1
        call_id = self.next_id
        self.ws.settimeout(timeout)
        self.ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") != call_id:
                continue
            if "error" in message:
                raise BrowserExtractError("CDP_ERROR", method, str(message["error"]))
            return message.get("result") or {}

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def extract_aweme_detail(
    target_url: str,
    *,
    edge_path: str,
    profile_dir: Path,
    expected_video_id: str | None = None,
    timeout: float = 36,
) -> dict[str, Any]:
    """Load a Douyin video in a private headless Edge profile and capture the signed page API response."""
    if not edge_path or not Path(edge_path).is_file():
        raise BrowserExtractError("EDGE_NOT_FOUND", "没有找到可用于本机解析的 Microsoft Edge。")
    profile_dir = profile_dir.resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    args = [
        edge_path,
        "--headless=new",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-component-update",
        "--disable-background-networking",
        "--remote-allow-origins=*",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1280,900",
        "about:blank",
    ]
    # Only used by the project's automated test runner, which runs inside a restricted sandbox.
    if os.environ.get("DOUYIN_SAVER_TEST_NO_SANDBOX") == "1":
        args.insert(2, "--no-sandbox")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        process = subprocess.Popen(
            args,
            cwd=str(profile_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise BrowserExtractError("EDGE_START_FAILED", "本机浏览器解析进程没能启动。", str(exc)) from exc

    cdp: _CDP | None = None
    try:
        page = _wait_for_page(port, min(12.0, timeout))
        if not page:
            raise BrowserExtractError(
                "EDGE_NOT_READY",
                "本机 Edge 没有及时响应。",
                "专用窗口可能还开着；关掉它后再试，或重启工具。",
            )
        cdp = _CDP(str(page["webSocketDebuggerUrl"]))
        cdp.call("Network.enable")
        cdp.call("Page.enable")
        try:
            cdp.call("Network.setCacheDisabled", {"cacheDisabled": True})
        except BrowserExtractError:
            pass
        cdp.call("Page.navigate", {"url": target_url})

        cdp.ws.settimeout(1.0)
        pending: dict[str, str] = {}
        deadline = time.time() + timeout
        last_error = ""
        while time.time() < deadline:
            try:
                message = json.loads(cdp.ws.recv())
            except cdp._websocket.WebSocketTimeoutException:
                continue
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                break
            method = message.get("method")
            params = message.get("params") or {}
            if method == "Network.responseReceived":
                response = params.get("response") or {}
                url = str(response.get("url") or "")
                request_id = str(params.get("requestId") or "")
                if "/aweme/v1/web/aweme/detail/" not in url or not request_id:
                    continue
                try:
                    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                    response_id = (query.get("aweme_id") or [""])[0]
                except ValueError:
                    response_id = ""
                if expected_video_id and response_id and response_id != expected_video_id:
                    continue
                pending[request_id] = response_id or (expected_video_id or "")
                continue
            if method == "Network.loadingFinished":
                request_id = str(params.get("requestId") or "")
                if request_id not in pending:
                    continue
                try:
                    body_result = cdp.call("Network.getResponseBody", {"requestId": request_id})
                    body = body_result.get("body") or ""
                    if body_result.get("base64Encoded"):
                        import base64
                        body = base64.b64decode(body).decode("utf-8", "replace")
                    parsed = json.loads(body)
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    continue
                if not isinstance(parsed, dict):
                    continue
                detail = parsed.get("aweme_detail")
                if not isinstance(detail, dict):
                    status_message = parsed.get("status_msg") or parsed.get("filter_detail") or ""
                    if status_message:
                        last_error = str(status_message)
                    continue
                detail_id = str(detail.get("aweme_id") or pending[request_id])
                if expected_video_id and detail_id != expected_video_id:
                    continue
                return detail
        if last_error:
            raise BrowserExtractError(
                "DETAIL_NOT_CAPTURED",
                "抖音页面没有返回可用的视频详情。",
                last_error,
            )
        raise BrowserExtractError(
            "DETAIL_TIMEOUT",
            "等待抖音页面加载视频信息超时。",
            f"timeout={timeout}s",
        )
    finally:
        if cdp is not None:
            try:
                cdp.call("Browser.close", timeout=3)
            except Exception:
                pass
            cdp.close()
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
