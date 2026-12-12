"""Build a shareable report from allowlisted values. Raw logs can contain signed URLs."""
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request


NOTIFICATIONS = {"recording":"已开始录制", "recording_error":"录制失败，请查看任务与日志",
                 "upload_done":"投稿已获得平台回执", "login_expired":"Bilibili 登录已失效，请重新扫码",
                 "low_disk":"录播或切片目录可用空间低于 256 MiB"}


def free_space(settings):
    result = {}
    for label, directory in (("录播",settings.recordings_path),("切片",settings.clips_path)):
        try:
            result[label] = shutil.disk_usage(directory).free
        except OSError:
            result[label] = None
    return result


def version(executable, argument):
    try:
        output = subprocess.run([executable, argument], capture_output=True, timeout=5,
                                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).stdout.decode("utf-8","replace")
        # Only export version numbers, never arbitrary executable output or environment values.
        match = re.search(r"(?m)^(?:ffmpeg version [nN-]?)?(\d+(?:[.-]\d+)*)",output)
        return match.group(1) if match else "未识别版本"
    except (OSError, subprocess.SubprocessError):
        return "无法执行"


def reachability(url):
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in {"http","https"} or not parts.hostname:
            return "地址未配置"
        host = "[" + parts.hostname + "]" if ":" in parts.hostname else parts.hostname
        origin = f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
        request = urllib.request.Request(origin + "/", method="HEAD")
        with urllib.request.urlopen(request, timeout=3) as response:
            return f"HTTP {int(response.status)}"
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"
    except (OSError, ValueError):
        return "连接失败"


def report(service, runtime_root):
    settings = service.settings
    ffmpeg = settings.ffmpeg_path
    bundled = runtime_root / "tools" / "ffmpeg.exe"
    if ffmpeg == "ffmpeg" and bundled.is_file():
        ffmpeg = str(bundled)
    lines = ["FFmpeg  " + version(ffmpeg,"-version")]
    try:
        yt = version(service.replay_downloader._executable(),"--version")
    except RuntimeError:
        yt = "未安装"
    lines.append("yt-dlp  " + yt)
    for label, size in free_space(settings).items():
        lines.append(label + "可用空间  " + ("未知" if size is None else f"{size/1024**3:.2f} GiB"))
    for label, url in (("Bilibili","https://api.bilibili.com"),("ASR", "https://dashscope.aliyuncs.com"),
                       ("AI", settings.llm_endpoint),("Brave","https://api.search.brave.com"),("Tavily","https://api.tavily.com")):
        lines.append(label + " 接口连通性  " + reachability(url))
    accounts = service.db.list_cookie_accounts()
    if not accounts:
        lines.append("Bilibili 账号  未配置")
    for row in accounts:
        state = "已停用" if not row["enabled"] else "登录有效" if row["last_status"]=="登录有效" else "请重新检查登录"
        lines.append(f"账号 #{int(row['id'])}  {state}")
    errors = service.db.list_tasks(5, ["error"])
    if not errors:
        lines.append("近期任务错误  无")
    for row in errors:
        detail = str(row.get("error") or "")
        reason = next((label for label in ("磁盘","文件不存在","超时","登录","证书","权限","FFmpeg","ASR") if label.casefold() in detail.casefold()), "执行失败")
        lines.append(f"任务 #{int(row['id'])}  {reason}（详见任务）")
    return "\n".join(lines)
