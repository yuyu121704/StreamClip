"""Replay discovery and local download."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from streamclip.config import Settings
from typing import Any
from collections.abc import Callable
from streamclip.common import TaskCancelled, parse_cookie, render_filename


def validate_replay_url(value: str, video_only: bool = False) -> str:
    """Accept Bilibili video/replay URLs and reject local/shell-like input."""
    url = str(value or "").strip()
    if re.fullmatch(r"BV[0-9A-Za-z]{8,}", url, re.IGNORECASE):
        return "https://www.bilibili.com/video/BV" + url[2:]
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("回放地址必须是 http(s) URL 或 BV 号")
    host = (parsed.hostname or "").lower()
    if not any(host == domain or host.endswith("." + domain) for domain in ("bilibili.com", "b23.tv")):
        raise ValueError("目前只支持 Bilibili 回放地址")
    if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("请使用不含账号密码或自定义端口的 Bilibili 链接")
    video = re.fullmatch(r"/video/(BV[0-9A-Za-z]{8,}|av\d+)/?", parsed.path, re.IGNORECASE)
    if video and (host == "bilibili.com" or host.endswith(".bilibili.com")):
        part = urllib.parse.parse_qs(parsed.query, keep_blank_values=True).get("p", ["1"])[-1]
        if not part.isascii() or not part.isdigit() or int(part) < 1:
            raise ValueError("录播分 P 序号必须是正整数")
        video_id = video.group(1)
        video_id = "BV" + video_id[2:] if video_id[:2].lower() == "bv" else video_id.lower()
        return "https://www.bilibili.com/video/" + video_id + (f"?p={int(part)}" if int(part) > 1 else "")
    if video_only and not (host == "b23.tv" and re.fullmatch(r"/[0-9A-Za-z]+/?", parsed.path)):
        raise ValueError("请输入单个 B 站录播视频链接或 BV 号；分 P 视频可在链接中指定 p")
    return url


def replay_source_id(url: str) -> str:
    """Return a stable BVID when present, otherwise a URL digest."""
    text = str(url or "").strip()
    match = re.search(r"/(BV[0-9A-Za-z]{8,})(?:[/?#]|$)", text, re.IGNORECASE)
    if match:
        part = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query).get("p", ["1"])[-1]
        # Keep the legacy first-part key so existing imports still deduplicate.
        return match.group(1).upper() + (f":p{int(part)}" if int(part) > 1 else "")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cookie_to_netscape(cookie: str) -> str:
    """Convert a browser Cookie header into a minimal Netscape cookie file."""
    rows = ["# Netscape HTTP Cookie File"]
    for name, value in parse_cookie(str(cookie or "")).items():
        if not name or not value:
            continue
        # Netscape format: domain, include-subdomains, path, secure, expiry,
        # name, value.  Session expiry (0) is accepted by yt-dlp.
        rows.append(".bilibili.com\tTRUE\t/\tTRUE\t0\t{}\t{}".format(name, value.replace("\n", "")))
    return "\n".join(rows) + "\n"


def _open_private_cookie_file(path: str, _flags: int) -> int:
    """Create an ACL-protected file. Keep it writable by yt-dlp, but deny delete sharing."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("descriptor", wintypes.LPVOID), ("inherit", wintypes.BOOL)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    volume = ctypes.create_unicode_buffer(32768)
    fs_flags = wintypes.DWORD()
    if not kernel.GetVolumePathNameW(os.path.abspath(path), volume, len(volume)) or not kernel.GetVolumeInformationW(
            volume, None, 0, None, None, ctypes.byref(fs_flags), None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    if not fs_flags.value & 0x8:  # FILE_PERSISTENT_ACLS
        raise RuntimeError("回放凭证临时目录所在磁盘不支持 Windows 文件访问权限")
    # TokenUser contains a SID pointer and attributes. A SID is at most 68 bytes.
    token_user = ctypes.create_string_buffer(128)
    required = wintypes.DWORD()
    if not advapi.GetTokenInformation(ctypes.c_void_p(-4), 1, token_user, len(token_user), ctypes.byref(required)):
        raise ctypes.WinError(ctypes.get_last_error())
    sid = ctypes.c_wchar_p()
    if not advapi.ConvertSidToStringSidW(ctypes.c_void_p.from_buffer(token_user), ctypes.byref(sid)):
        raise ctypes.WinError(ctypes.get_last_error())
    sd = ctypes.c_void_p()
    try:
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(f"D:P(A;;FA;;;{sid.value})", 1, ctypes.byref(sd), None):
            raise ctypes.WinError(ctypes.get_last_error())
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), sd, False)
        kernel.CreateFileW.restype = wintypes.HANDLE
        # GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, CREATE_NEW, FILE_ATTRIBUTE_TEMPORARY.
        handle = kernel.CreateFileW(path, 0x40000000, 3, ctypes.byref(attrs), 1, 0x100, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
        except OSError:
            kernel.CloseHandle(wintypes.HANDLE(handle))
            raise
    finally:
        kernel.LocalFree(sd)
        kernel.LocalFree(sid)


class ReplayDownloader:
    """Download a Bilibili replay through an optional yt-dlp executable."""

    def __init__(self, settings: Settings, cancel_event: threading.Event | None = None):
        self.settings = settings
        self._cancel_event = cancel_event
        self._process_lock = threading.Lock()
        self._processes: set[subprocess.Popen[Any]] = set()
        self._cookie_dir = Path(settings.base_dir) / "tmp"
        if self._cookie_dir.is_dir() and not self._cookie_dir.lstat().st_file_attributes & 0x400:
            for path in self._cookie_dir.glob("liveclip-cookie-*.txt"):
                # An active downloader holds the file without FILE_SHARE_DELETE.
                with suppress(PermissionError):
                    path.unlink(missing_ok=True)

    @contextmanager
    def _cookie_file(self, cookie: str):
        if not cookie.strip():
            yield None
            return
        self._cookie_dir.mkdir(parents=True, exist_ok=True)
        if self._cookie_dir.lstat().st_file_attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise RuntimeError("回放凭证临时目录不能是重解析点")
        path = self._cookie_dir / f"liveclip-cookie-{secrets.token_hex(16)}.txt"
        with ExitStack() as cleanup, open(path, "xb", opener=_open_private_cookie_file) as handle:
            cleanup.callback(path.unlink, missing_ok=True)
            handle.write(cookie_to_netscape(cookie).encode("utf-8"))
            handle.flush()
            yield path

    def cancel(self, target: subprocess.Popen[Any] | None = None) -> None:
        with self._process_lock:
            processes = [target] if target else list(self._processes)
        for process in processes:
            if process.poll() is not None:
                continue
            if os.name == "nt":
                # yt-dlp can spawn FFmpeg; terminating only the parent leaks it.
                result = subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        timeout=2, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if result.returncode and process.poll() is None:
                    raise RuntimeError("无法结束回放下载进程及其媒体子进程")
            else:
                process.terminate()
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    raise RuntimeError("回放下载进程未退出，不能安全关闭程序") from None
                process.kill()
                process.wait()

    def _executable(self) -> str:
        from app import runtime_root
        configured = str(self.settings.yt_dlp_path or "yt-dlp").strip() or "yt-dlp"
        if configured in {"yt-dlp", "yt-dlp.exe"}:
            bundled = runtime_root() / "tools" / "yt-dlp.exe"
            if bundled.is_file():
                return str(bundled)
        candidate = Path(configured)
        if candidate.exists() and candidate.is_file():
            return str(candidate)
        found = shutil.which(configured)
        if found:
            return found
        raise RuntimeError("找不到 yt-dlp。请安装 yt-dlp，或在设置中填写其完整路径")

    @staticmethod
    def _find_output(directory: Path, stem: str, before: set[Path]) -> Path | None:
        candidates = [
            path for path in directory.glob(stem + ".*")
            if path.is_file() and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".flv", ".ts", ".mov", ".m4v"}
        ]
        if not candidates:
            # yt-dlp may normalize Unicode or choose a different extension;
            # the newest non-sidecar media file is the safest fallback.
            candidates = [
                path for path in directory.iterdir()
                if path not in before and path.is_file() and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".flv", ".ts", ".mov", ".m4v"}
            ]
        return max(candidates, key=lambda path: path.stat().st_mtime_ns) if candidates else None

    def download(
        self,
        url: str,
        output_dir: Path,
        title: str = "",
        cookie: str = "",
        progress: Callable[[str], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Path:
        clean_url = validate_replay_url(url, video_only=True)
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        progress = progress or (lambda _message: None)
        cancel = cancel or (lambda: False)
        executable = self._executable()
        stem = render_filename(title or "回放", 90)
        # Include a short URL digest so two videos with the same title never
        # overwrite one another.  yt-dlp fills the extension in the template.
        stem = f"{stem}_{hashlib.sha1(clean_url.encode('utf-8')).hexdigest()[:10]}"
        template = output_dir / (stem + ".%(ext)s")
        before = set(output_dir.iterdir())
        args = [
            executable,
            "--ignore-config",
            "--no-playlist",
            "--newline",
            "--no-warnings",
            "--no-part",
            "--write-info-json",
            "--write-subs",
            "--sub-langs", "danmaku",
            "--sub-format", "xml",
            "--ffmpeg-location", self.settings.ffmpeg_path,
            "--merge-output-format",
            "mp4",
            "--output",
            str(template),
            "--",
            clean_url,
        ]
        rate = str(self.settings.download_rate_limit or "").strip()
        if rate:
            args[1:1] = ["--limit-rate", rate]
        retries = max(0, int(self.settings.download_retry_count or 0))
        timeout = max(60, int(self.settings.download_timeout or 1800))
        with self._cookie_file(cookie) as cookie_file:
            if cookie_file:
                args[1:1] = ["--cookies", str(cookie_file)]
            for attempt in range(retries + 1):
                if cancel() or (self._cancel_event and self._cancel_event.is_set()):
                    raise TaskCancelled("回放下载已取消")
                progress(f"下载回放（第 {attempt + 1}/{retries + 1} 次）…")
                with self._process_lock:
                    if self._cancel_event and self._cancel_event.is_set():
                        raise TaskCancelled("回放下载已取消")
                    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    self._processes.add(process)
                started = time.monotonic()
                output_lines: list[str] = []
                line_queue: queue.Queue[str | None] = queue.Queue()

                def read_output(*, line_queue=line_queue, process=process) -> None:
                    try:
                        if process.stdout:
                            for output_line in process.stdout:
                                line_queue.put(output_line.rstrip())
                    finally:
                        line_queue.put(None)

                reader = threading.Thread(target=read_output, name="yt-dlp-output", daemon=True)
                reader.start()
                try:
                    while True:
                        if cancel() or (self._cancel_event and self._cancel_event.is_set()):
                            self.cancel(process)
                            raise TaskCancelled("回放下载已取消")
                        if time.monotonic() - started > timeout:
                            self.cancel(process)
                            raise RuntimeError("yt-dlp 下载超时")
                        try:
                            line = line_queue.get(timeout=0.2)
                        except queue.Empty:
                            line = ""
                        if line is None:
                            if process.poll() is not None:
                                break
                            continue
                        if line:
                            output_lines.append(line)
                            match = re.search(r"(\d+(?:\.\d+)?)%", line)
                            if match:
                                progress(f"回放下载进度 {float(match.group(1)):.1f}%")
                            elif line:
                                progress(line[-300:])
                        elif process.poll() is not None:
                            break
                    code = process.wait(timeout=20)
                except subprocess.TimeoutExpired as exc:
                    self.cancel(process)
                    raise RuntimeError("yt-dlp 下载超时") from exc
                finally:
                    with self._process_lock:
                        if process.poll() is not None:
                            self._processes.discard(process)
                if code == 0:
                    result = self._find_output(output_dir, stem, before)
                    if result and result.stat().st_size > 0:
                        # Metadata supplies the title; timed danmaku is a separate XML file.
                        progress(f"回放下载完成：{result.name}")
                        return result
                detail = "\n".join(output_lines[-5:])[-1000:]
                if attempt < retries:
                    progress(f"回放下载失败，{min(30, 2 ** attempt)} 秒后重试")
                    if self._cancel_event:
                        self._cancel_event.wait(min(30, 2 ** attempt))
                    else:
                        time.sleep(min(30, 2 ** attempt))
                else:
                    raise RuntimeError(f"yt-dlp 下载失败（退出码 {code}）：{detail}")
        raise RuntimeError("未找到 yt-dlp 输出文件")

    def discover(self, url: str, limit: int = 30, cookie: str = "") -> list[dict[str, Any]]:
        """Resolve a configured replay/playlist source without downloading media."""
        clean_url = validate_replay_url(url)
        executable = self._executable()
        args = [executable, "--flat-playlist", "--dump-single-json", "--skip-download", "--no-warnings", "--playlist-end", str(max(1, min(100, int(limit)))), "--", clean_url]
        try:
            with self._cookie_file(cookie) as cookie_file:
                if cookie_file:
                    args[1:1] = ["--cookies", str(cookie_file)]
                if self._cancel_event is None:
                    completed = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                else:
                    with self._process_lock:
                        if self._cancel_event.is_set():
                            raise TaskCancelled("回放发现已取消")
                        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                        self._processes.add(process)
                    try:
                        stdout, stderr = process.communicate(timeout=300)
                    except subprocess.TimeoutExpired:
                        self.cancel(process)
                        process.communicate()
                        raise
                    finally:
                        with self._process_lock:
                            if process.poll() is not None:
                                self._processes.discard(process)
                    if self._cancel_event.is_set():
                        raise TaskCancelled("回放发现已取消")
                    completed = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("回放发现超时") from exc
        if completed.returncode != 0:
            raise RuntimeError(f"回放发现失败：{completed.stderr[-800:]}")
        payload: Any = None
        for candidate in (completed.stdout.strip(), completed.stderr.strip()):
            if not candidate:
                continue
            try:
                payload = json.loads(candidate)
                break
            except json.JSONDecodeError:
                for line in candidate.splitlines():
                    try:
                        payload = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
                if payload is not None:
                    break
        if not isinstance(payload, dict):
            raise RuntimeError("yt-dlp 回放发现返回格式异常")
        entries = payload.get("entries") if isinstance(payload.get("entries"), list) else [payload]
        result: list[dict[str, Any]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            item_url = str(item.get("webpage_url") or item.get("original_url") or item.get("url") or "").strip()
            item_id = str(item.get("id") or "").strip()
            if item_id and not item_url.startswith("http") and item_id.upper().startswith("BV"):
                item_url = "https://www.bilibili.com/video/" + item_id.upper()
            if not item_url:
                continue
            result.append({"id": item_id or item_url, "bvid": item_id if item_id.upper().startswith("BV") else "", "title": str(item.get("title") or item.get("fulltitle") or item_id or "回放"), "url": item_url, "created_at": item.get("timestamp") or item.get("upload_date") or "", "length": str(item.get("duration_string") or item.get("duration") or ""), "cover": str(item.get("thumbnail") or ""), "description": str(item.get("description") or "")})
        return result
