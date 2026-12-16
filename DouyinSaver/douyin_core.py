from __future__ import annotations

import hashlib
import http.client
import importlib
import importlib.metadata
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any

from browser_extractor import BrowserExtractError, extract_aweme_detail


APP_LABEL = "douyin-saver"
APP_VERSION = "1.0.0"
MAX_HISTORY = 50
INSPECT_TTL = 60 * 60 * 2
COVER_TTL = 60 * 60
ALLOWED_BROWSERS = {"", "dedicated", "edge", "chrome", "firefox"}
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
TRAILING_PUNCTUATION = ".,;:!?)]}>，。；：！？、）】）》」』"
PYPI_JSON_URL = "https://pypi.org/pypi/yt-dlp/json"
MAX_UPDATE_BYTES = 30 * 1024 * 1024


class EngineError(Exception):
    def __init__(self, code: str, message: str, hint: str = "", detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.detail = detail

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "detail": self.detail,
        }


def _now() -> float:
    return time.time()


def _format_bytes(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return ""
    if size <= 0:
        return ""
    units = ("B", "KB", "MB", "GB", "TB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    if index == 0:
        return f"{int(size)} {units[index]}"
    return f"{size:.1f} {units[index]}"


def _safe_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _json_after_prefix(line: str, prefix: str) -> Any:
    raw = line[len(prefix):].strip()
    if not raw:
        return None
    return json.loads(raw)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    for match in re.finditer(r"(?m)^\s*\{", text):
        start = text.find("{", match.start())
        try:
            obj, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            candidates.append(obj)
    if candidates:
        for obj in reversed(candidates):
            if "formats" in obj or "entries" in obj or "id" in obj:
                return obj
        return candidates[-1]
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _pad_version(version: tuple[int, ...], width: int) -> tuple[int, ...]:
    return version + (0,) * max(0, width - len(version))


def _python_allows(requires_python: str | None, current: tuple[int, int, int]) -> bool:
    if not requires_python:
        return True
    for raw_clause in requires_python.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        match = re.fullmatch(r"(>=|<=|==|!=|>|<|~=)\s*(\d+(?:\.\d+)*)(\.\*)?", clause)
        if not match:
            return False
        operator, raw_version, wildcard = match.groups()
        target = tuple(int(part) for part in raw_version.split("."))
        width = max(len(target), len(current))
        left = _pad_version(current, width)
        right = _pad_version(target, width)
        if operator == ">=" and not left >= right:
            return False
        if operator == "<=" and not left <= right:
            return False
        if operator == ">" and not left > right:
            return False
        if operator == "<" and not left < right:
            return False
        if operator == "==":
            if wildcard:
                if left[: len(target)] != target:
                    return False
            elif left != right:
                return False
        if operator == "!=":
            if wildcard:
                if left[: len(target)] == target:
                    return False
            elif left == right:
                return False
        if operator == "~=":
            if len(target) < 2 or left < right or left[: len(target) - 1] != target[:-1]:
                return False
    return True


def _find_first_existing(paths: list[str]) -> str | None:
    for path in paths:
        if path and Path(path).is_file():
            return path
    return None


class DouyinCore:
    def __init__(self, app_dir: Path):
        self.app_dir = app_dir.resolve()
        self.data_dir = self.app_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.history_path = self.data_dir / "history.json"
        self.edge_profile_dir = self.data_dir / "edge-profile"
        self.auto_browser_profile_dir = self.data_dir / "browser-profile"
        self.default_output_dir = Path.home() / "Downloads" / "抖音保存"
        self.runtime_dir = self.app_dir / "runtime"
        self.site_packages = self.runtime_dir / "Lib" / "site-packages"
        self._lock = threading.RLock()
        self._update_lock = threading.Lock()
        self._browser_extract_lock = threading.Lock()
        self.inspects: dict[str, dict[str, Any]] = {}
        self.covers: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._streams: dict[str, Any] = {}
        self.engine_version = self._read_engine_version()
        self.browser_paths = self._detect_browsers()

    # ------------------------------------------------------------------
    # Configuration and browser helpers
    # ------------------------------------------------------------------

    def _read_engine_version(self) -> str:
        site = getattr(self, "site_packages", self.app_dir / "runtime" / "Lib" / "site-packages")
        try:
            for dist_info in sorted(site.glob("yt_dlp-*.dist-info"), reverse=True):
                metadata = dist_info / "METADATA"
                if not metadata.is_file():
                    continue
                for line in metadata.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("Version:"):
                        version = line.split(":", 1)[1].strip()
                        if version:
                            return version
        except OSError:
            pass
        try:
            return importlib.metadata.version("yt-dlp")
        except importlib.metadata.PackageNotFoundError:
            return "未安装"

    def _detect_browsers(self) -> dict[str, str | None]:
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        return {
            "edge": _find_first_existing([
                os.path.join(program_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(program_files, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(local_app_data, "Microsoft", "Edge", "Application", "msedge.exe"),
            ]),
            "chrome": _find_first_existing([
                os.path.join(program_files, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(program_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(local_app_data, "Google", "Chrome", "Application", "chrome.exe"),
            ]),
            "firefox": _find_first_existing([
                os.path.join(program_files, "Mozilla Firefox", "firefox.exe"),
                os.path.join(program_files_x86, "Mozilla Firefox", "firefox.exe"),
            ]),
        }

    def browser_options(self) -> list[dict[str, Any]]:
        return [
            {
                "value": "",
                "label": "自动解析（推荐，不读取个人 Cookie）",
                "available": True,
            },
            {
                "value": "dedicated",
                "label": "本工具专用窗口（推荐备用）",
                "available": bool(self.browser_paths.get("edge")),
            },
            {
                "value": "edge",
                "label": "本机 Edge 的登录状态",
                "available": bool(self.browser_paths.get("edge")),
            },
            {
                "value": "chrome",
                "label": "本机 Chrome 的登录状态",
                "available": bool(self.browser_paths.get("chrome")),
            },
            {
                "value": "firefox",
                "label": "本机 Firefox 的登录状态",
                "available": bool(self.browser_paths.get("firefox")),
            },
        ]

    def config(self) -> dict[str, Any]:
        return {
            "app": APP_LABEL,
            "app_version": APP_VERSION,
            "engine_version": self.engine_version,
            "default_output_dir": str(self.default_output_dir),
            "browsers": self.browser_options(),
        }

    def open_dedicated_browser(self) -> dict[str, Any]:
        edge = self.browser_paths.get("edge")
        if not edge:
            raise EngineError(
                "BROWSER_NOT_FOUND",
                "这台电脑上暂时没有找到 Microsoft Edge。",
                "可以改用本机 Chrome 或 Firefox 的登录状态。",
            )
        self.edge_profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            edge,
            f"--user-data-dir={self.edge_profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=msEdgeFirstRunExperience",
            "--new-window",
            "https://www.douyin.com/",
        ]
        try:
            subprocess.Popen(
                args,
                cwd=str(self.edge_profile_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise EngineError(
                "BROWSER_OPEN_FAILED",
                "没能打开专用窗口。",
                "请确认 Microsoft Edge 可以正常启动。",
                str(exc),
            ) from exc
        return {
            "ok": True,
            "message": "专用窗口已打开。访问抖音页面后把窗口关掉，再回来解析。",
        }

    def _browser_args(self, browser: str, *, downloading: bool = False) -> list[str]:
        if browser not in ALLOWED_BROWSERS:
            raise EngineError("BAD_BROWSER", "不支持的浏览器选项。", "请重新选择解析方式。")
        if not browser:
            return []
        if browser == "dedicated":
            if not self.browser_paths.get("edge"):
                raise EngineError("BROWSER_NOT_FOUND", "没有找到 Microsoft Edge。")
            profile = self.edge_profile_dir / "Default"
            if not profile.exists():
                hint = (
                    "点击“打开专用窗口”，等抖音页面加载完成后关闭该窗口，再重新解析。"
                    if not downloading else
                    "请在解析前打开一次专用窗口，然后重新解析该链接。"
                )
                raise EngineError(
                    "COOKIE_PROFILE_MISSING",
                    "还没有准备好本工具的专用登录窗口。",
                    hint,
                )
            return ["--cookies-from-browser", f"edge:{profile}"]
        return ["--cookies-from-browser", browser]

    # ------------------------------------------------------------------
    # Input and subprocess helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_douyin_host(host: str) -> bool:
        host = (host or "").lower().rstrip(".")
        return (
            host == "douyin.com"
            or host.endswith(".douyin.com")
            or host == "iesdouyin.com"
            or host.endswith(".iesdouyin.com")
        )

    def extract_douyin_url(self, text: str) -> str:
        if not isinstance(text, str) or not text.strip():
            raise EngineError(
                "NO_LINK",
                "还没有粘贴链接。",
                "请把抖音分享链接或整段分享文字粘贴到输入框里。",
            )
        found_non_douyin = False
        for raw in URL_RE.findall(text):
            cleaned = raw.rstrip(TRAILING_PUNCTUATION)
            try:
                parsed = urllib.parse.urlsplit(cleaned)
            except ValueError:
                continue
            if parsed.scheme.lower() not in {"http", "https"}:
                continue
            if not self._is_douyin_host(parsed.hostname or ""):
                found_non_douyin = True
                continue
            return urllib.parse.urlunsplit((
                "https",
                parsed.netloc,
                parsed.path or "/",
                parsed.query,
                "",
            ))
        if found_non_douyin:
            raise EngineError(
                "NOT_DOUYIN",
                "这段内容里的链接不是抖音链接。",
                "目前只支持 douyin.com 和 iesdouyin.com 的链接，请重新复制抖音分享内容。",
            )
        raise EngineError(
            "NO_LINK",
            "没有在这段文字里找到可用链接。",
            "请从抖音的“分享 → 复制链接”重新复制，并粘贴完整内容。",
        )

    def _subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        return env

    def _ytdlp_base(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-playlist",
            "--no-warnings",
            "--color",
            "never",
        ]

    @staticmethod
    def _creation_flags() -> int:
        return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    def _run_ytdlp(self, args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=self._subprocess_env(),
                creationflags=self._creation_flags(),
            )
        except subprocess.TimeoutExpired as exc:
            raise EngineError(
                "TIMEOUT",
                "解析超时了。",
                "可能是当前网络连接抖音较慢，请稍后重试。",
            ) from exc
        except OSError as exc:
            raise EngineError(
                "ENGINE_START_FAILED",
                "解析引擎没能启动。",
                "请确认工具文件夹完整，尤其是 runtime 文件夹没有被删除。",
                str(exc),
            ) from exc

    def _friendly_ytdlp_error(self, raw: str, browser: str, *, downloading: bool = False) -> EngineError:
        lower = raw.lower()
        technical = raw.strip()[-1200:]
        if (
            "fresh cookies" in lower
            or "cookies are needed" in lower
            or "login required" in lower
            or "sign in" in lower
            or "http error 403" in lower
        ):
            if browser:
                hint = (
                    "请在所选浏览器里打开一次 www.douyin.com，确认页面能正常显示；"
                    "也可以切换到“本工具专用窗口”，在专用窗口里登录后再试。"
                )
            else:
                hint = (
                    "先点击“打开专用窗口”，访问抖音后关闭窗口，再把“遇到验证时使用”"
                    "改为“本工具专用窗口（推荐备用）”重新解析。"
                )
            return EngineError(
                "NEED_COOKIES",
                "抖音要求先完成一次网页验证。",
                hint,
                technical,
            )
        if (
            "cookiesfrombrowser" in lower
            or "failed to decrypt" in lower
            or "could not copy" in lower
            or "could not find" in lower and "cookie" in lower
            or "no such file" in lower and "cookie" in lower
        ):
            return EngineError(
                "COOKIE_READ_FAILED",
                "没能读取所选浏览器的登录状态。",
                "请关闭浏览器后重试，或改用“本工具专用窗口（推荐备用）”。",
                technical,
            )
        if "unsupported url" in lower or "no video formats found" in lower:
            return EngineError(
                "UNSUPPORTED",
                "这个作品暂时无法作为视频解析。",
                "图文作品、直播回放或已经失效的链接可能无法保存；请确认这是普通视频作品。",
                technical,
            )
        if any(token in lower for token in (
            "video unavailable",
            "not available",
            "has been removed",
            "deleted",
            "private video",
            "this video is private",
        )):
            return EngineError(
                "UNAVAILABLE",
                "这个视频目前不可用。",
                "它可能已被作者删除、设为私密，或当前账号没有查看权限。",
                technical,
            )
        if "timed out" in lower or "timeout" in lower:
            return EngineError(
                "TIMEOUT",
                "连接抖音超时了。",
                "请检查网络后再试一次。",
                technical,
            )
        if "winerror 10013" in lower or "permissiondenied" in lower or "permission denied" in lower:
            return EngineError(
                "WRITE_FAILED",
                "视频没能写入保存文件夹。",
                "请换一个自己有权限写入的文件夹，例如“下载”里的文件夹。",
                technical,
            )
        return EngineError(
            "ENGINE_FAILED",
            "下载没有完成。" if downloading else "这次没能解析成功。",
            "可能是链接已经失效，或抖音刚刚调整了验证规则。可以先更新解析引擎；仍不行时请换专用窗口再试。",
            technical,
        )

    # ------------------------------------------------------------------
    # Inspect
    # ------------------------------------------------------------------

    def _cleanup_caches(self) -> None:
        now = _now()
        with self._lock:
            expired_inspects = [key for key, value in self.inspects.items() if value["expires"] <= now]
            for key in expired_inspects:
                self.inspects.pop(key, None)
            expired_covers = [key for key, value in self.covers.items() if value["expires"] <= now]
            for key in expired_covers:
                self.covers.pop(key, None)

    @staticmethod
    def _codec_kind(vcodec: str) -> str:
        value = (vcodec or "").lower()
        if "avc" in value or "h264" in value:
            return "h264"
        if "hev" in value or "h265" in value or "bytevc1" in value:
            return "h265"
        return "other"

    def _build_quality_options(
        self,
        raw_formats: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, str | None]]:
        combined: list[dict[str, Any]] = []
        for index, fmt in enumerate(raw_formats or []):
            if not isinstance(fmt, dict):
                continue
            vcodec = str(fmt.get("vcodec") or "none").lower()
            acodec = str(fmt.get("acodec") or "none").lower()
            format_note = str(fmt.get("format_note") or "")
            if vcodec in {"", "none"} or acodec in {"", "none"}:
                continue
            if "unplayable" in format_note.lower() or "bytevc2" in vcodec:
                continue
            protocol = str(fmt.get("protocol") or "https").lower()
            if protocol not in {"https", "http"}:
                continue
            format_id = fmt.get("format_id")
            if format_id is None:
                continue
            format_id = str(format_id)
            try:
                height = int(fmt.get("height") or 0)
            except (TypeError, ValueError):
                height = 0
            try:
                width = int(fmt.get("width") or 0)
            except (TypeError, ValueError):
                width = 0
            try:
                tbr = float(fmt.get("tbr") or 0)
            except (TypeError, ValueError):
                tbr = 0.0
            try:
                filesize = float(fmt.get("filesize") or fmt.get("filesize_approx") or 0)
            except (TypeError, ValueError):
                filesize = 0.0
            codec = self._codec_kind(vcodec)
            watermarked = "watermark" in format_note.lower()
            direct = "direct video" in format_note.lower()
            combined.append({
                "format_id": format_id,
                "height": height,
                "width": width,
                "codec": codec,
                "vcodec": vcodec,
                "note": format_note,
                "watermarked": watermarked,
                "direct": direct,
                "tbr": tbr,
                "filesize": filesize,
                "index": index,
            })

        if not combined:
            return [], {"q0": None}

        preferred_pool = [item for item in combined if item["codec"] == "h264"]
        if not preferred_pool:
            preferred_pool = [item for item in combined if item["codec"] != "other"]
        if not preferred_pool:
            preferred_pool = combined

        clean_pool = [item for item in preferred_pool if not item["watermarked"]]
        if clean_pool:
            preferred_pool = clean_pool

        best_by_key: dict[tuple[int, str], dict[str, Any]] = {}
        for item in preferred_pool:
            key = (item["height"], item["codec"])
            score = (
                1 if item["direct"] else 0,
                item["tbr"],
                item["filesize"],
                item["index"],
            )
            existing = best_by_key.get(key)
            if existing is None or score > existing["_score"]:
                item = {**item, "_score": score}
                best_by_key[key] = item

        chosen = sorted(
            best_by_key.values(),
            key=lambda item: (item["height"], item["codec"] == "h264", item["tbr"], item["filesize"]),
            reverse=True,
        )[:6]
        if not chosen:
            return [], {"q0": None}

        options: list[dict[str, Any]] = []
        format_map: dict[str, str | None] = {}
        for index, item in enumerate(chosen):
            key = f"q{index}"
            height = item["height"]
            resolution = f"{height}P" if height else "原始画质"
            if item["codec"] == "h264":
                codec_label = "H.264 · Windows 可直接播放"
            elif item["codec"] == "h265":
                codec_label = "H.265 · 部分电脑需要额外解码器"
            else:
                codec_label = "视频原始编码"
            size_label = _format_bytes(item["filesize"])
            note_parts = [codec_label]
            if item["direct"]:
                note_parts.append("优先使用的直连源")
            if size_label:
                note_parts.append(f"约 {size_label}")
            if item["tbr"]:
                note_parts.append(f"{item['tbr']:.0f} kbps")
            options.append({
                "key": key,
                "resolution": resolution,
                "codec": item["codec"],
                "label": resolution,
                "description": " · ".join(note_parts),
                "filesize": int(item["filesize"]) if item["filesize"] else None,
                "height": height or None,
                "recommended": index == 0,
            })
            format_map[key] = item["format_id"]

        return options, format_map

    @staticmethod
    def _video_id_from_url(url: str) -> str | None:
        try:
            parsed = urllib.parse.urlsplit(url)
            query = urllib.parse.parse_qs(parsed.query)
        except ValueError:
            return None
        for candidate in [
            *re.findall(r"/(?:video|note)/([0-9]{10,25})", parsed.path),
            *(query.get("modal_id") or []),
        ]:
            if re.fullmatch(r"[0-9]{10,25}", str(candidate)):
                return str(candidate)
        return None

    @staticmethod
    def _tbr_from_url_key(url_key: str) -> float:
        match = re.search(r"_(\d{3,6})$", url_key or "")
        if not match:
            return 0.0
        try:
            return float(match.group(1)) / 1000.0
        except ValueError:
            return 0.0

    def _build_browser_quality_options(
        self,
        video: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        candidates: list[dict[str, Any]] = []

        def add_addr(
            addr: Any,
            *,
            codec: str,
            tbr: float,
            source: str,
        ) -> None:
            if not isinstance(addr, dict):
                return
            urls: list[str] = []
            seen_urls: set[str] = set()
            for raw in addr.get("url_list") or []:
                if not isinstance(raw, str) or not raw.startswith(("http://", "https://")):
                    continue
                if raw in seen_urls:
                    continue
                seen_urls.add(raw)
                urls.append(raw)
            if not urls:
                return
            try:
                width = int(addr.get("width") or 0)
                height = int(addr.get("height") or 0)
                data_size = int(addr.get("data_size") or 0)
            except (TypeError, ValueError):
                width = height = data_size = 0
            url_key = str(addr.get("url_key") or "")
            resolution_match = re.search(r"_(?:h264|bytevc1|h265)_(\d+)p_", url_key, re.I)
            if resolution_match:
                resolution_number = int(resolution_match.group(1))
            else:
                edges = [edge for edge in (width, height) if edge > 0]
                resolution_number = min(edges) if edges else 0
            if resolution_number == 2160:
                resolution_label = "4K"
            elif resolution_number > 0:
                resolution_label = f"{resolution_number}P"
            else:
                resolution_label = "原始画质"
            candidates.append({
                "urls": urls,
                "codec": codec,
                "tbr": float(tbr or 0.0),
                "source": source,
                "width": width,
                "height": height,
                "data_size": data_size,
                "resolution_number": resolution_number,
                "resolution_label": resolution_label,
                "url_key": url_key,
                "score": (
                    data_size,
                    float(tbr or 0.0),
                    1 if source == "play_addr" else 0,
                ),
            })

        play_addr = video.get("play_addr")
        if isinstance(play_addr, dict):
            play_key = str(play_addr.get("url_key") or "")
            add_addr(
                play_addr,
                codec="h265" if video.get("is_h265") or "bytevc1" in play_key.lower() else "h264",
                tbr=self._tbr_from_url_key(play_key),
                source="play_addr",
            )
        play_h264 = video.get("play_addr_h264")
        if isinstance(play_h264, dict):
            add_addr(
                play_h264,
                codec="h264",
                tbr=self._tbr_from_url_key(str(play_h264.get("url_key") or "")),
                source="play_addr",
            )
        play_h265 = video.get("play_addr_265")
        if isinstance(play_h265, dict):
            add_addr(
                play_h265,
                codec="h265",
                tbr=self._tbr_from_url_key(str(play_h265.get("url_key") or "")),
                source="play_addr",
            )

        for entry in video.get("bit_rate") or []:
            if not isinstance(entry, dict):
                continue
            # "dash" entries contain separate audio/video tracks. Only combined MP4 entries
            # can be saved without bundling a costly or platform-specific video muxer.
            if str(entry.get("format") or "").lower() != "mp4":
                continue
            codec = "h265" if entry.get("is_bytevc1") or entry.get("is_h265") else "h264"
            try:
                tbr = float(entry.get("bit_rate") or 0) / 1000.0
            except (TypeError, ValueError):
                tbr = 0.0
            add_addr(
                entry.get("play_addr"),
                codec=codec,
                tbr=tbr,
                source="bit_rate",
            )

        if not candidates:
            return [], {}

        h264_candidates = [item for item in candidates if item["codec"] == "h264"]
        pool = h264_candidates or candidates
        best_by_resolution: dict[tuple[int, str], dict[str, Any]] = {}
        for item in pool:
            key = (item["resolution_number"], item["codec"])
            existing = best_by_resolution.get(key)
            if existing is None or item["score"] > existing["score"]:
                best_by_resolution[key] = item

        chosen = sorted(
            best_by_resolution.values(),
            key=lambda item: (
                item["resolution_number"],
                item["codec"] == "h264",
                item["tbr"],
                item["data_size"],
            ),
            reverse=True,
        )[:6]
        options: list[dict[str, Any]] = []
        format_map: dict[str, dict[str, Any]] = {}
        for index, item in enumerate(chosen):
            key = f"q{index}"
            codec_label = (
                "H.264 · Windows 可直接播放"
                if item["codec"] == "h264"
                else "H.265 · 部分电脑需要额外解码器"
            )
            size_label = _format_bytes(item["data_size"])
            parts = [codec_label, "直连 MP4"]
            if size_label:
                parts.append(f"约 {size_label}")
            if item["tbr"]:
                parts.append(f"{item['tbr']:.0f} kbps")
            options.append({
                "key": key,
                "resolution": item["resolution_label"],
                "codec": item["codec"],
                "label": item["resolution_label"],
                "description": " · ".join(parts),
                "filesize": item["data_size"] or None,
                "height": item["height"] or None,
                "recommended": index == 0,
            })
            format_map[key] = {
                "urls": item["urls"],
                "data_size": item["data_size"],
                "width": item["width"],
                "height": item["height"],
                "codec": item["codec"],
                "tbr": item["tbr"],
            }
        return options, format_map

    def _inspect_from_aweme_detail(
        self,
        detail: dict[str, Any],
        browser: str,
    ) -> dict[str, Any]:
        video_id = str(detail.get("aweme_id") or "")
        if not re.fullmatch(r"[0-9]{10,25}", video_id):
            raise EngineError(
                "UNAVAILABLE",
                "抖音没有返回有效的视频信息。",
                "这个作品可能已经删除、设为私密，或当前浏览器状态没有查看权限。",
            )
        video = detail.get("video")
        if not isinstance(video, dict):
            raise EngineError(
                "UNSUPPORTED",
                "这个作品不是可保存的视频。",
                "图文作品和直播暂不支持；请分享一个普通视频作品。",
            )
        options, format_map = self._build_browser_quality_options(video)
        if not options:
            raise EngineError(
                "UNSUPPORTED",
                "这个视频没有可直接保存的合并音视频流。",
                "它可能是图文作品、直播，或只提供了需要付费解码器/额外合成器的格式。",
            )

        title = str(detail.get("desc") or detail.get("caption") or f"抖音视频 {video_id}").strip()
        title = re.sub(r"\s+", " ", title)[:180] or f"抖音视频 {video_id}"
        author_obj = detail.get("author") if isinstance(detail.get("author"), dict) else {}
        author = str(
            author_obj.get("nickname")
            or author_obj.get("unique_id")
            or author_obj.get("short_id")
            or "抖音用户"
        ).strip()[:80]
        try:
            duration = int(round(float(video.get("duration") or 0) / 1000.0))
        except (TypeError, ValueError):
            duration = 0

        cover_url = None
        for cover_name in ("origin_cover", "cover_original_scale", "cover", "dynamic_cover"):
            cover = video.get(cover_name)
            if not isinstance(cover, dict):
                continue
            for candidate in cover.get("url_list") or []:
                if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                    cover_url = candidate
                    break
            if cover_url:
                break
        cover_proxy_url = None
        if cover_url:
            cover_token = uuid.uuid4().hex
            with self._lock:
                self.covers[cover_token] = {"url": cover_url, "expires": _now() + COVER_TTL}
            cover_proxy_url = f"/api/cover/{cover_token}"

        statistics = detail.get("statistics") if isinstance(detail.get("statistics"), dict) else {}
        inspect_token = uuid.uuid4().hex
        record = {
            "expires": _now() + INSPECT_TTL,
            "url": f"https://www.douyin.com/video/{video_id}",
            "video_id": video_id,
            "title": title,
            "author": author,
            "browser": browser,
            "source": "browser",
            "format_map": format_map,
            "quality_labels": {item["key"]: item["description"] for item in options},
        }
        with self._lock:
            self.inspects[inspect_token] = record
        has_h264 = any(item["codec"] == "h264" for item in options)
        return {
            "inspect_token": inspect_token,
            "video_id": video_id,
            "title": title,
            "author": author,
            "duration": duration,
            "cover_url": cover_proxy_url,
            "qualities": options,
            "stats": {
                "likes": _safe_int(statistics.get("digg_count")),
                "comments": _safe_int(statistics.get("comment_count")),
                "favorites": _safe_int(statistics.get("collect_count")),
                "shares": _safe_int(statistics.get("share_count")),
            },
            "quality_note": (
                "已通过本机浏览器读取抖音页面，并优先选择 H.264 合并 MP4 画质。"
                if has_h264
                else "这个视频没有提供 H.264 版本，已显示原始可用画质。"
            ),
        }

    def _browser_inspect(
        self,
        original_url: str,
        browser: str,
        previous_error: EngineError,
    ) -> dict[str, Any]:
        edge = self.browser_paths.get("edge")
        if not edge:
            raise previous_error
        profile_dir = (
            self.edge_profile_dir
            if browser == "dedicated"
            else self.auto_browser_profile_dir
        )
        expected_id = self._video_id_from_url(original_url)
        with self._browser_extract_lock:
            try:
                detail = extract_aweme_detail(
                    original_url,
                    edge_path=edge,
                    profile_dir=profile_dir,
                    expected_video_id=expected_id,
                    timeout=38,
                )
            except BrowserExtractError as exc:
                if exc.code in {"EDGE_NOT_READY", "EDGE_START_FAILED"}:
                    hint = (
                        "请先关掉已经打开的专用登录窗口，再重新解析；"
                        "如果仍然失败，重启工具后再试。"
                    )
                elif exc.code == "DETAIL_TIMEOUT":
                    hint = (
                        "抖音页面加载较慢或弹出了验证。可以点击“打开专用窗口”完成一次访问，"
                        "关闭窗口后改用“本工具专用窗口”再解析。"
                    )
                else:
                    hint = (
                        "请点击“打开专用窗口”，在专用窗口中访问或登录抖音，关闭窗口后"
                        "选择“本工具专用窗口”重新解析。"
                    )
                raise EngineError(
                    "BROWSER_FALLBACK_FAILED",
                    "自动浏览器解析没有拿到视频信息。",
                    hint,
                    f"{exc.code}: {exc.message}\n{exc.detail}".strip(),
                ) from exc
        return self._inspect_from_aweme_detail(detail, browser)

    def inspect(self, text: str, browser: str = "") -> dict[str, Any]:
        self._cleanup_caches()
        browser = browser if isinstance(browser, str) else ""
        if browser not in ALLOWED_BROWSERS:
            raise EngineError("BAD_BROWSER", "不支持的浏览器选项。", "请重新选择解析方式。")
        url = self.extract_douyin_url(text)
        browser_args = self._browser_args(browser)
        args = self._ytdlp_base() + [
            "--skip-download",
            "--dump-single-json",
            "--socket-timeout",
            "20",
            "--retries",
            "2",
            "--extractor-retries",
            "1",
        ] + browser_args + [url]
        result = self._run_ytdlp(args, timeout=85)
        info = _extract_json_object(result.stdout)
        if result.returncode != 0 or not info:
            raw = "\n".join(part for part in (result.stderr, result.stdout) if part)
            ytdlp_error = self._friendly_ytdlp_error(raw, browser)
            if (
                self.browser_paths.get("edge")
                and ytdlp_error.code
                in {"NEED_COOKIES", "COOKIE_READ_FAILED", "ENGINE_FAILED", "TIMEOUT"}
            ):
                return self._browser_inspect(url, browser, ytdlp_error)
            raise ytdlp_error
        if info.get("entries"):
            entries = [entry for entry in info["entries"] if isinstance(entry, dict)]
            if entries:
                info = entries[0]
            else:
                raise EngineError("UNSUPPORTED", "没有从这个链接里找到视频。", "请确认分享的是单个视频作品。")

        video_id = str(info.get("id") or "")
        if not re.fullmatch(r"[0-9]{10,25}", video_id):
            path_match = re.search(r"/(?:video|note)/([0-9]{10,25})", url)
            if path_match:
                video_id = path_match.group(1)
        if not video_id:
            raise EngineError(
                "UNSUPPORTED",
                "没有识别到有效的视频编号。",
                "请确认分享的是单个抖音视频，而不是主页、合集或图文作品。",
            )
        canonical_url = f"https://www.douyin.com/video/{video_id}"
        title = str(info.get("title") or info.get("description") or f"抖音视频 {video_id}").strip()
        title = re.sub(r"\s+", " ", title)[:180] or f"抖音视频 {video_id}"
        author = str(
            info.get("uploader")
            or info.get("channel")
            or info.get("creator")
            or "抖音用户"
        ).strip()[:80]
        duration = _safe_int(info.get("duration")) or 0
        options, format_map = self._build_quality_options(info.get("formats") or [])
        if not options:
            # The default selector is only used when yt-dlp exposes no usable format IDs.
            options = [{
                "key": "q0",
                "resolution": "最佳兼容画质",
                "codec": "auto",
                "label": "最佳兼容画质",
                "description": "由解析引擎自动选择可播放的 MP4 流",
                "filesize": None,
                "height": None,
                "recommended": True,
            }]
            format_map = {"q0": None}

        thumbnail_url = info.get("thumbnail")
        if not thumbnail_url:
            thumbnails = info.get("thumbnails") or []
            for thumb in reversed(thumbnails):
                if isinstance(thumb, dict) and thumb.get("url"):
                    thumbnail_url = thumb["url"]
                    break
        cover_url = None
        if isinstance(thumbnail_url, str) and thumbnail_url.startswith(("http://", "https://")):
            cover_token = uuid.uuid4().hex
            with self._lock:
                self.covers[cover_token] = {"url": thumbnail_url, "expires": _now() + COVER_TTL}
            cover_url = f"/api/cover/{cover_token}"

        inspect_token = uuid.uuid4().hex
        quality_labels = {item["key"]: item["description"] for item in options}
        record = {
            "expires": _now() + INSPECT_TTL,
            "url": canonical_url,
            "video_id": video_id,
            "title": title,
            "author": author,
            "browser": browser,
            "format_map": format_map,
            "quality_labels": quality_labels,
        }
        with self._lock:
            self.inspects[inspect_token] = record

        return {
            "inspect_token": inspect_token,
            "video_id": video_id,
            "title": title,
            "author": author,
            "duration": duration,
            "cover_url": cover_url,
            "qualities": options,
            "stats": {
                "likes": _safe_int(info.get("like_count")),
                "comments": _safe_int(info.get("comment_count")),
                "favorites": _safe_int(info.get("save_count")),
                "shares": _safe_int(info.get("repost_count")),
            },
            "quality_note": (
                "已优先显示 H.264 兼容画质，Windows 通常无需另装解码器。"
                if any(item["codec"] == "h264" for item in options)
                else "这个视频没有提供 H.264 版本，已显示原始可用画质。"
            ),
        }

    def fetch_cover(self, token: str) -> tuple[bytes, str]:
        self._cleanup_caches()
        with self._lock:
            record = self.covers.get(token)
        if not record:
            raise EngineError("COVER_EXPIRED", "封面已过期。", "重新解析即可显示封面。")
        request = urllib.request.Request(
            record["url"],
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0 Safari/537.36"
                ),
                "Referer": "https://www.douyin.com/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                content_type = response.headers.get_content_type() or "image/jpeg"
                data = response.read(6 * 1024 * 1024 + 1)
        except (OSError, urllib.error.URLError) as exc:
            raise EngineError("COVER_FAILED", "封面加载失败。", "不影响视频解析与保存。", str(exc)) from exc
        if len(data) > 6 * 1024 * 1024:
            raise EngineError("COVER_FAILED", "封面文件过大。", "不影响视频解析与保存。")
        if not content_type.startswith("image/"):
            raise EngineError("COVER_FAILED", "封面不是图片格式。", "不影响视频解析与保存。")
        return data, content_type

    # ------------------------------------------------------------------
    # Download jobs
    # ------------------------------------------------------------------

    def normalize_output_dir(self, raw: Any) -> Path:
        if raw is None or str(raw).strip() == "":
            return self.default_output_dir
        value = str(raw).strip().strip('"').strip("'")
        value = os.path.expandvars(os.path.expanduser(value))
        path = Path(value)
        if not path.is_absolute():
            path = Path.home() / path
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise EngineError(
                "BAD_OUTPUT_DIR",
                "保存文件夹无法创建或没有写入权限。",
                "请换一个自己能写入的文件夹，例如下载目录里的“抖音保存”。",
                str(exc),
            ) from exc
        if not path.is_dir():
            raise EngineError("BAD_OUTPUT_DIR", "保存位置不是文件夹。", "请填写一个文件夹路径。")
        return path

    def start_download(self, inspect_token: str, quality: str, output_dir: Any) -> dict[str, Any]:
        self._cleanup_caches()
        with self._lock:
            inspect_record = self.inspects.get(str(inspect_token or ""))
            if not inspect_record:
                raise EngineError(
                    "INSPECT_EXPIRED",
                    "这次解析结果已经过期。",
                    "请重新粘贴链接并解析一次。",
                )
            record = {
                **inspect_record,
                "format_map": dict(inspect_record["format_map"]),
                "quality_labels": dict(inspect_record["quality_labels"]),
            }
        quality_key = str(quality or "q0")
        if quality_key not in record["format_map"]:
            raise EngineError("BAD_QUALITY", "请选择一个可用的视频画质。")
        outdir = self.normalize_output_dir(output_dir)
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id,
            "state": "queued",
            "percent": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "speed": None,
            "eta": None,
            "title": record["title"],
            "author": record["author"],
            "path": None,
            "output_dir": str(outdir),
            "error": None,
            "history_id": None,
            "created_at": _now(),
            "updated_at": _now(),
            "cancel_requested": False,
        }
        with self._lock:
            self.jobs[job_id] = job
        thread = threading.Thread(
            target=self._download_worker,
            args=(job_id, record, quality_key, outdir),
            name=f"download-{job_id[:8]}",
            daemon=True,
        )
        thread.start()
        return {"job_id": job_id}

    def _update_job(self, job_id: str, **changes: Any) -> None:
        with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                return
            job.update(changes)
            job["updated_at"] = _now()

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self.jobs.get(str(job_id or ""))
            if not job:
                raise EngineError("JOB_NOT_FOUND", "找不到这个下载任务。", "重新解析并开始保存即可。")
            payload = dict(job)
        payload["cancel_requested"] = None
        payload.pop("cancel_requested", None)
        return payload

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self.jobs.get(str(job_id or ""))
            if not job:
                raise EngineError("JOB_NOT_FOUND", "找不到这个下载任务。")
            if job["state"] in {"done", "error", "cancelled"}:
                return self.get_job(job_id)
            job["cancel_requested"] = True
            process = self._processes.get(job["id"])
            stream = self._streams.get(job["id"])
        if process and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        return {"ok": True, "job_id": job_id}

    def _find_downloaded_file(self, outdir: Path, video_id: str, started_at: float) -> Path | None:
        try:
            candidates = []
            marker = f"[{video_id}]"
            for path in outdir.iterdir():
                if marker not in path.name:
                    continue
                if not path.is_file():
                    continue
                if path.suffix.lower() in {".part", ".ytdl", ".temp", ".tmp", ".json"}:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_size > 0 and stat.st_mtime >= started_at - 10:
                    candidates.append((stat.st_mtime, stat.st_size, path))
            if not candidates:
                return None
            candidates.sort(reverse=True)
            return candidates[0][2]
        except OSError:
            return None

    def _make_history_record(
        self,
        job_id: str,
        record: dict[str, Any],
        path: Path,
        quality_key: str,
    ) -> dict[str, Any]:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        history_id = uuid.uuid4().hex
        return {
            "id": history_id,
            "video_id": record["video_id"],
            "title": record["title"],
            "author": record["author"],
            "path": str(path),
            "filename": path.name,
            "size": size,
            "quality": record["quality_labels"].get(quality_key, ""),
            "saved_at": int(_now()),
        }

    @staticmethod
    def _sanitize_filename_part(value: str) -> str:
        text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", str(value or ""))
        text = re.sub(r"\s+", " ", text).strip(" .")
        if not text:
            text = "抖音视频"
        if text.upper() in {
            "CON", "PRN", "AUX", "NUL",
            "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
            "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
        }:
            text = f"_{text}"
        return text[:76].rstrip(" .") or "抖音视频"

    def _unique_download_path(self, outdir: Path, title: str, video_id: str) -> Path:
        safe_title = self._sanitize_filename_part(title)
        stem = f"{safe_title} [{video_id}]"
        candidate = outdir / f"{stem}.mp4"
        index = 2
        while candidate.exists():
            candidate = outdir / f"{stem} ({index}).mp4"
            index += 1
        return candidate

    @staticmethod
    def _open_direct_stream(urls: list[str], part_path: Path) -> tuple[Any, str, int, int]:
        headers_base = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0 Safari/537.36"
            ),
            "Referer": "https://www.douyin.com/",
            "Accept": "*/*",
        }
        for _attempt in range(2):
            try:
                offset = part_path.stat().st_size if part_path.exists() else 0
            except OSError:
                offset = 0
            restart = False
            for url in urls:
                headers = dict(headers_base)
                if offset > 0:
                    headers["Range"] = f"bytes={offset}-"
                request = urllib.request.Request(url, headers=headers)
                try:
                    response = urllib.request.urlopen(request, timeout=35)
                except urllib.error.HTTPError as exc:
                    if exc.code == 416 and offset > 0:
                        restart = True
                        break
                    continue
                except (OSError, urllib.error.URLError):
                    continue
                status = int(response.getcode() or 200)
                if offset > 0 and status == 206:
                    content_range = response.headers.get("Content-Range") or ""
                    match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range.strip(), re.I)
                    try:
                        content_length = int(response.headers.get("Content-Length") or "0") or 0
                    except ValueError:
                        content_length = 0
                    if match:
                        range_start = int(match.group(1))
                        if range_start != offset:
                            response.close()
                            restart = True
                            break
                        total = int(match.group(3)) if match.group(3) != "*" else offset + content_length
                    else:
                        total = offset + content_length
                    return response, "ab", offset, total
                if status == 200:
                    try:
                        total = int(response.headers.get("Content-Length") or "0") or 0
                    except ValueError:
                        total = 0
                    # The server ignored Range (or this is a fresh download), so start cleanly.
                    return response, "wb", 0, total
                response.close()
            if restart:
                try:
                    part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            break
        raise EngineError(
            "STREAM_OPEN_FAILED",
            "没能连接到抖音的视频文件。",
            "视频临时地址可能已经过期，请重新解析后马上保存；也请检查网络连接。",
        )

    def _direct_download_worker(
        self,
        job_id: str,
        record: dict[str, Any],
        quality_key: str,
        outdir: Path,
        spec: dict[str, Any],
    ) -> None:
        response = None
        part_path: Path | None = None
        final_path: Path | None = None
        try:
            urls = [
                url for url in (spec.get("urls") or [])
                if isinstance(url, str) and url.startswith(("http://", "https://"))
            ]
            if not urls:
                raise EngineError(
                    "VIDEO_URL_MISSING",
                    "视频地址为空。",
                    "请重新解析该链接。",
                )
            final_path = self._unique_download_path(outdir, record["title"], record["video_id"])
            part_path = final_path.with_name(final_path.name + ".part")
            response, mode, offset, total = self._open_direct_stream(urls, part_path)
            with self._lock:
                self._streams[job_id] = response
            self._update_job(
                job_id,
                state="downloading",
                percent=round(offset / total * 100.0, 2) if total > 0 else 0.0,
                downloaded_bytes=offset,
                total_bytes=total,
            )
            downloaded = offset
            last_update = 0.0
            last_update_time = _now()
            last_update_bytes = offset
            incomplete_error: http.client.IncompleteRead | None = None
            try:
                with part_path.open(mode) as output_file:
                    while True:
                        with self._lock:
                            if self.jobs.get(job_id, {}).get("cancel_requested"):
                                raise EngineError("CANCELLED", "下载已取消。")
                        try:
                            chunk = response.read(128 * 1024)
                        except http.client.IncompleteRead as exc:
                            chunk = exc.partial or b""
                            incomplete_error = exc
                        if not chunk:
                            break
                        output_file.write(chunk)
                        downloaded += len(chunk)
                        now = _now()
                        if now - last_update >= 0.15 or (total > 0 and downloaded >= total):
                            elapsed = max(0.001, now - last_update_time)
                            speed = max(0.0, (downloaded - last_update_bytes) / elapsed)
                            eta = (
                                max(0, int((total - downloaded) / speed))
                                if total > 0 and speed > 0 else None
                            )
                            last_update = now
                            last_update_time = now
                            last_update_bytes = downloaded
                            percent = (downloaded / total * 100.0) if total > 0 else 0.0
                            self._update_job(
                                job_id,
                                state="downloading",
                                percent=round(max(0.0, min(100.0, percent)), 2),
                                downloaded_bytes=downloaded,
                                total_bytes=total or downloaded,
                                speed=speed,
                                eta=eta,
                            )
                        if incomplete_error is not None:
                            break
            finally:
                try:
                    response.close()
                except Exception:
                    pass
                with self._lock:
                    self._streams.pop(job_id, None)

            with self._lock:
                cancel_requested = bool(self.jobs.get(job_id, {}).get("cancel_requested"))
            if cancel_requested:
                self._update_job(job_id, state="cancelled", speed=None, eta=None)
                return
            if total > 0 and downloaded < total:
                raise EngineError(
                    "STREAM_INCOMPLETE",
                    "视频下载到一半时连接中断了。",
                    "已下载的部分会保留，重新点“继续保存”通常可以从断点续传。",
                    str(incomplete_error or f"{downloaded}/{total}"),
                )
            if downloaded <= 0:
                raise EngineError("EMPTY_VIDEO", "下载到的视频文件是空的。", "请重新解析后再试。")
            if part_path.exists():
                os.replace(part_path, final_path)
            if not final_path.is_file():
                raise EngineError("FILE_NOT_FOUND", "下载完成但找不到最终文件。", "请换一个保存文件夹重试。")

            history_record = self._make_history_record(job_id, record, final_path, quality_key)
            self._append_history(history_record)
            self._update_job(
                job_id,
                state="done",
                percent=100.0,
                downloaded_bytes=downloaded,
                total_bytes=total or downloaded,
                speed=None,
                eta=0,
                path=str(final_path),
                history_id=history_record["id"],
                error=None,
            )
        except EngineError as exc:
            with self._lock:
                cancel_requested = bool(self.jobs.get(job_id, {}).get("cancel_requested"))
            if exc.code == "CANCELLED" or cancel_requested:
                self._update_job(job_id, state="cancelled", speed=None, eta=None)
            else:
                self._update_job(job_id, state="error", error=exc.as_dict(), speed=None, eta=None)
        except Exception as exc:
            with self._lock:
                cancel_requested = bool(self.jobs.get(job_id, {}).get("cancel_requested"))
            if cancel_requested:
                self._update_job(job_id, state="cancelled", speed=None, eta=None)
                return
            error = EngineError(
                "STREAM_FAILED",
                "保存视频时连接意外中断。",
                "已下载的部分会保留，可以重新点“继续保存”尝试断点续传。",
                f"{type(exc).__name__}: {exc}",
            )
            self._update_job(job_id, state="error", error=error.as_dict(), speed=None, eta=None)
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            with self._lock:
                self._streams.pop(job_id, None)

    def _download_worker(
        self,
        job_id: str,
        record: dict[str, Any],
        quality_key: str,
        outdir: Path,
    ) -> None:
        format_spec = record["format_map"].get(quality_key)
        if isinstance(format_spec, dict):
            self._direct_download_worker(job_id, record, quality_key, outdir, format_spec)
            return
        started_at = _now()
        format_id = format_spec
        result_path: Path | None = None
        raw_log: list[str] = []
        process: subprocess.Popen[str] | None = None
        try:
            browser_args = self._browser_args(record["browser"], downloading=True)
            args = self._ytdlp_base() + [
                "--newline",
                "--no-simulate",
                "--continue",
                "--progress-delta",
                "0.15",
                "--progress-template",
                "download:__PROGRESS__%(progress)j",
                "--print",
                "after_move:__DONE__%(filepath)j",
                "--paths",
                f"home:{outdir}",
                "-o",
                "%(title).80s [%(id)s].%(ext)s",
                "--socket-timeout",
                "25",
                "--retries",
                "5",
            ]
            if format_id:
                args += ["-f", str(format_id)]
            else:
                args += [
                    "-f",
                    "best[vcodec^=avc1][acodec!=none]/best[vcodec^=h264][acodec!=none]/"
                    "best[ext=mp4][acodec!=none]/best",
                ]
            args += browser_args + [record["url"]]

            process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self._subprocess_env(),
                creationflags=self._creation_flags(),
            )
            with self._lock:
                self._processes[job_id] = process
            self._update_job(job_id, state="downloading")

            assert process.stdout is not None
            for line in process.stdout:
                line = line.rstrip("\r\n")
                if line.startswith("__PROGRESS__"):
                    try:
                        progress = _json_after_prefix(line, "__PROGRESS__")
                    except (json.JSONDecodeError, TypeError):
                        progress = None
                    if isinstance(progress, dict):
                        downloaded = _safe_int(progress.get("downloaded_bytes")) or 0
                        total = _safe_int(progress.get("total_bytes")) or _safe_int(
                            progress.get("total_bytes_estimate")
                        ) or 0
                        percent = (downloaded / total * 100.0) if total > 0 else 0.0
                        percent = max(0.0, min(100.0, percent))
                        speed = progress.get("speed")
                        eta = progress.get("eta")
                        self._update_job(
                            job_id,
                            state="downloading",
                            percent=round(percent, 2),
                            downloaded_bytes=downloaded,
                            total_bytes=total,
                            speed=float(speed) if isinstance(speed, (int, float)) else None,
                            eta=int(eta) if isinstance(eta, (int, float)) else None,
                        )
                    continue
                if line.startswith("__DONE__"):
                    try:
                        filepath = _json_after_prefix(line, "__DONE__")
                    except (json.JSONDecodeError, TypeError):
                        filepath = None
                    if isinstance(filepath, str) and filepath.strip():
                        result_path = Path(filepath)
                    continue
                if line.strip():
                    raw_log.append(line)
                    if len(raw_log) > 60:
                        raw_log = raw_log[-60:]

            returncode = process.wait()
            with self._lock:
                cancel_requested = bool(self.jobs.get(job_id, {}).get("cancel_requested"))
            if cancel_requested:
                self._update_job(job_id, state="cancelled", speed=None, eta=None)
                return
            if returncode != 0:
                error = self._friendly_ytdlp_error("\n".join(raw_log), record["browser"], downloading=True)
                self._update_job(job_id, state="error", error=error.as_dict(), speed=None, eta=None)
                return

            if result_path is None or not result_path.is_file():
                result_path = self._find_downloaded_file(outdir, record["video_id"], started_at)
            if result_path is None or not result_path.is_file():
                error = EngineError(
                    "FILE_NOT_FOUND",
                    "下载已经结束，但没有在保存文件夹里找到视频文件。",
                    "请检查保存文件夹是否存在同名文件，或换一个文件夹后重试。",
                    "\n".join(raw_log[-20:]),
                )
                self._update_job(job_id, state="error", error=error.as_dict(), speed=None, eta=None)
                return

            history_record = self._make_history_record(job_id, record, result_path, quality_key)
            self._append_history(history_record)
            try:
                size = result_path.stat().st_size
            except OSError:
                size = 0
            self._update_job(
                job_id,
                state="done",
                percent=100.0,
                downloaded_bytes=size,
                total_bytes=size or self.get_job(job_id).get("total_bytes") or 0,
                speed=None,
                eta=0,
                path=str(result_path),
                history_id=history_record["id"],
                error=None,
            )
        except EngineError as exc:
            self._update_job(job_id, state="error", error=exc.as_dict(), speed=None, eta=None)
        except Exception as exc:  # Keep a worker crash from leaving a job unfinished forever.
            error = EngineError(
                "DOWNLOAD_CRASHED",
                "下载任务意外中断。",
                "请重新解析后再试一次。",
                f"{type(exc).__name__}: {exc}",
            )
            self._update_job(job_id, state="error", error=error.as_dict(), speed=None, eta=None)
        finally:
            with self._lock:
                self._processes.pop(job_id, None)
            if process and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # History and local file actions
    # ------------------------------------------------------------------

    def _read_history_unlocked(self) -> list[dict[str, Any]]:
        if not self.history_path.exists():
            return []
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict) and item.get("id")]

    def get_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._read_history_unlocked()[:MAX_HISTORY]

    def _write_history_unlocked(self, items: list[dict[str, Any]]) -> None:
        temp_path = self.history_path.with_suffix(".json.tmp")
        temp_path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_path, self.history_path)

    def _append_history(self, record: dict[str, Any]) -> None:
        with self._lock:
            items = self._read_history_unlocked()
            items.insert(0, record)
            self._write_history_unlocked(items[:MAX_HISTORY])

    def clear_history(self) -> dict[str, Any]:
        with self._lock:
            self._write_history_unlocked([])
        return {"ok": True}

    def open_record(self, record_id: str, kind: str) -> dict[str, Any]:
        if kind not in {"file", "folder"}:
            raise EngineError("BAD_OPEN_KIND", "不支持打开这个位置。")
        with self._lock:
            record = next((item for item in self._read_history_unlocked() if item.get("id") == record_id), None)
        if not record:
            raise EngineError("RECORD_NOT_FOUND", "这条保存记录已经不存在。", "刷新页面后再试。")
        target = Path(str(record.get("path") or ""))
        if kind == "file":
            if not target.is_file():
                raise EngineError(
                    "FILE_MISSING",
                    "视频文件已经被移动或删除。",
                    "可以打开所在文件夹，看看是否被改名或移动。",
                )
            open_path = target
        else:
            open_path = target.parent
            if not open_path.is_dir():
                raise EngineError("FOLDER_MISSING", "保存文件夹已经不存在。", "重新下载一次即可。")
        self._launch_local_path(open_path)
        return {"ok": True}

    @staticmethod
    def _launch_local_path(path: Path) -> None:
        try:
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError as exc:
            raise EngineError("OPEN_FAILED", "系统没能打开这个位置。", "可以按页面显示的路径手动打开。", str(exc)) from exc

    # ------------------------------------------------------------------
    # Free engine updater (PyPI official release)
    # ------------------------------------------------------------------

    def _fetch_pypi_release(self) -> dict[str, Any]:
        request = urllib.request.Request(
            PYPI_JSON_URL,
            headers={"User-Agent": f"DouyinSaver/{APP_VERSION} (personal local tool)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                data = json.load(response)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            raise EngineError(
                "UPDATE_NETWORK",
                "检查更新时没能连接到软件源。",
                "请确认电脑可以联网后再试；不更新也不影响继续使用当前版本。",
                str(exc),
            ) from exc
        current_python = sys.version_info[:3]
        candidates: list[tuple[tuple[int, ...], str, dict[str, Any], dict[str, Any]]] = []
        releases = data.get("releases") if isinstance(data, dict) else None
        if not isinstance(releases, dict):
            raise EngineError("UPDATE_BAD_DATA", "软件源返回了无法识别的数据。", "请稍后再试。")
        for version, files in releases.items():
            if not re.fullmatch(r"\d+(?:\.\d+){1,3}", str(version)) or not isinstance(files, list):
                continue
            for file_info in files:
                if not isinstance(file_info, dict) or file_info.get("yanked"):
                    continue
                filename = str(file_info.get("filename") or "")
                if not filename.endswith("-py3-none-any.whl"):
                    continue
                if not _python_allows(file_info.get("requires_python"), current_python):
                    continue
                url = str(file_info.get("url") or "")
                try:
                    parsed = urllib.parse.urlsplit(url)
                    size = int(file_info.get("size") or 0)
                except (ValueError, TypeError):
                    continue
                if parsed.scheme != "https" or parsed.hostname != "files.pythonhosted.org":
                    continue
                if size <= 0 or size > MAX_UPDATE_BYTES:
                    continue
                candidates.append((_version_key(str(version)), str(version), file_info, data.get("info") or {}))
                break
        if not candidates:
            raise EngineError(
                "UPDATE_NO_COMPATIBLE",
                "没有找到适合当前运行环境的更新。",
                "当前版本可以继续使用；如果以后需要，请下载新版工具包。",
            )
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, version, file_info, info = candidates[0]
        current = self._read_engine_version()
        available = _version_key(version) > _version_key(current)
        return {
            "current": current,
            "latest": version,
            "update_available": available,
            "file": file_info,
            "info": info,
        }

    def _safe_extract_wheel(self, data: bytes, target: Path) -> None:
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise EngineError("UPDATE_BAD_WHEEL", "下载到的更新包不完整。", "请稍后再试。") from exc
        with archive:
            for info in archive.infolist():
                name = info.filename
                path = Path(name)
                if path.is_absolute() or ".." in path.parts or (path.drive and path.drive != ""):
                    raise EngineError("UPDATE_UNSAFE", "更新包内容不安全，已停止安装。")
            archive.extractall(target)

    def _apply_wheel(self, wheel_data: bytes, temp_dir: Path, expected_version: str) -> None:
        extracted = temp_dir / "extracted"
        extracted.mkdir(parents=True, exist_ok=True)
        self._safe_extract_wheel(wheel_data, extracted)
        new_package = extracted / "yt_dlp"
        dist_infos = list(extracted.glob("yt_dlp-*.dist-info"))
        if not new_package.is_dir() or not (new_package / "__init__.py").is_file() or not dist_infos:
            raise EngineError("UPDATE_BAD_WHEEL", "更新包结构与预期不符。", "当前版本没有被改动，请稍后重试。")
        new_dist = dist_infos[0]
        site = self.site_packages
        if not site.is_dir():
            raise EngineError("UPDATE_BAD_RUNTIME", "找不到内嵌运行环境。", "请确认 runtime 文件夹完整。")
        backup = self.data_dir / f"update-backup-{int(_now())}"
        backup.mkdir(parents=True, exist_ok=True)
        old_targets = [site / "yt_dlp"] + list(site.glob("yt_dlp-*.dist-info"))
        moved: list[tuple[Path, Path]] = []
        try:
            for target in old_targets:
                if target.exists():
                    destination = backup / target.name
                    shutil.move(str(target), str(destination))
                    moved.append((destination, target))
            shutil.move(str(new_package), str(site / "yt_dlp"))
            shutil.move(str(new_dist), str(site / new_dist.name))
        except Exception:
            for target in [site / "yt_dlp", site / new_dist.name]:
                if target.exists():
                    if target.is_dir():
                        shutil.rmtree(target, ignore_errors=True)
                    else:
                        try:
                            target.unlink()
                        except OSError:
                            pass
            for source, target in moved:
                if source.exists() and not target.exists():
                    try:
                        shutil.move(str(source), str(target))
                    except OSError:
                        pass
            raise
        importlib.invalidate_caches()
        self.engine_version = self._read_engine_version()
        try:
            shutil.rmtree(backup)
        except OSError:
            pass

    def update_engine(self) -> dict[str, Any]:
        with self._update_lock:
            with self._lock:
                active = any(
                    job["state"] in {"queued", "downloading"}
                    for job in self.jobs.values()
                )
            if active:
                raise EngineError(
                    "UPDATE_BUSY",
                    "当前有视频正在下载。",
                    "请等下载结束或取消下载后，再更新解析引擎。",
                )
            release = self._fetch_pypi_release()
            if not release["update_available"]:
                self.engine_version = release["current"]
                return {
                    "ok": True,
                    "updated": False,
                    "current": release["current"],
                    "latest": release["latest"],
                    "message": f"已是最新版本（{release['current']}）。",
                }
            file_info = release["file"]
            url = str(file_info["url"])
            request = urllib.request.Request(
                url,
                headers={"User-Agent": f"DouyinSaver/{APP_VERSION} (personal local tool)"},
            )
            try:
                with urllib.request.urlopen(request, timeout=45) as response:
                    wheel = response.read(MAX_UPDATE_BYTES + 1)
            except (OSError, urllib.error.URLError) as exc:
                raise EngineError(
                    "UPDATE_DOWNLOAD_FAILED",
                    "更新包下载失败。",
                    "请检查网络后重试；当前版本没有被改动。",
                    str(exc),
                ) from exc
            if len(wheel) > MAX_UPDATE_BYTES:
                raise EngineError("UPDATE_TOO_LARGE", "更新包大小异常，已停止安装。")
            expected_hash = str((file_info.get("digests") or {}).get("sha256") or "").lower()
            actual_hash = hashlib.sha256(wheel).hexdigest()
            if not expected_hash or actual_hash != expected_hash:
                raise EngineError(
                    "UPDATE_HASH_MISMATCH",
                    "更新包校验失败，已停止安装。",
                    "当前版本没有被改动，请稍后再试。",
                )
            temp_dir = self.data_dir / f"update-temp-{uuid.uuid4().hex}"
            temp_dir.mkdir(parents=True, exist_ok=True)
            try:
                self._apply_wheel(wheel, temp_dir, release["latest"])
            except EngineError:
                raise
            except Exception as exc:
                raise EngineError(
                    "UPDATE_INSTALL_FAILED",
                    "更新安装失败，已恢复原版本。",
                    "当前版本通常仍可继续使用；请稍后再试。",
                    f"{type(exc).__name__}: {exc}",
                ) from exc
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
            installed = self._read_engine_version()
            return {
                "ok": True,
                "updated": True,
                "current": installed,
                "latest": release["latest"],
                "message": f"解析引擎已免费更新到 {installed}。",
            }
