"""Bilibili account and live client."""
from __future__ import annotations

from email.utils import parsedate_to_datetime
import http.client
import http.cookiejar
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any
from collections.abc import Callable
from streamclip.common import TaskCancelled, USER_AGENT, format_seconds, parse_cookie


def bilibili_login_uid(cookie: str) -> str:
    values = parse_cookie(cookie)
    uid = values.get("DedeUserID", "")
    if any(char in cookie for char in "\r\n\x00") or not re.fullmatch(r"[1-9]\d*", uid) or not values.get("SESSDATA") or not values.get("bili_jct"):
        raise ValueError("登录信息不完整，请刷新二维码重新登录。")
    return uid


def validate_bilibili_login_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        valid = parsed.scheme == "https" and (host == "bilibili.com" or host.endswith(".bilibili.com")) and parsed.port in (None, 443) and not parsed.username and not parsed.password
    except ValueError:
        valid = False
    if not valid or len(url) > 4096 or any(char in url for char in "\r\n\x00"):
        raise ValueError("二维码接口返回了不可信的登录地址，请刷新重试。")
    return url


class _QrLoginNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        # 逐跳校验登录域名，并在凭证齐全时结束，避免票据流向其他站点。
        return None


class BilibiliCooldown(RuntimeError):
    def __init__(self, remaining: int, reason: str = ""):
        self.remaining = remaining
        super().__init__(f"Bilibili 风控冷却中，约 {remaining} 秒后重试" + (f"（{reason}）" if reason else ""))


class BilibiliBackoff:
    def __init__(self):
        self._lock = threading.Lock()
        self._deadlines: dict[str, float] = {}

    @staticmethod
    def account_key(account_id: int, cookie: str) -> str:
        values = parse_cookie(cookie)
        uid = values.get("DedeUserID", "") if values.get("SESSDATA") else ""
        return "uid:" + uid if uid.isdecimal() else f"account:{account_id}"

    def guard(self, account: str) -> None:
        remaining = self.remaining(account)
        if remaining:
            raise BilibiliCooldown(remaining)

    def response(self, account: str, code: int, retry_after: str = "") -> None:
        if code not in (403,412,429,-352) and not (code == 503 and retry_after):
            return
        delay = 30 if code == 403 else 60
        value = retry_after.strip()
        if value.isascii() and value.isdecimal():
            # More than 15 digits already exceeds any representable HTTP-date.
            delay = int(value) if len(value) <= 15 else 10**15
        elif value:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo:
                    delay = math.ceil(date.timestamp() - time.time())
            except (TypeError, ValueError, OSError, OverflowError):
                pass
        self.defer(account, delay)
        raise BilibiliCooldown(self.remaining(account), "-352" if code == -352 else f"HTTP {code}")

    def defer(self, account: str, seconds: float) -> None:
        with self._lock:
            self._deadlines[account] = max(self._deadlines.get(account, 0.0), time.monotonic() + max(1.0, seconds))

    def remaining(self, account: str) -> int:
        with self._lock:
            remaining = max(0, math.ceil(self._deadlines.get(account, 0.0) - time.monotonic()))
            if not remaining:
                self._deadlines.pop(account, None)
            return remaining


class BilibiliClient:
    def __init__(self, cookie_getter: Callable[[], str | tuple[int, str]], backoff: BilibiliBackoff | None = None):
        self.cookie_getter = cookie_getter
        self._backoff = backoff or BilibiliBackoff()
        self._last_account = ""

    def _credentials(self) -> tuple[int, str]:
        value = self.cookie_getter()
        return value if isinstance(value, tuple) else (0, value)

    def _cooldown_remaining(self) -> int:
        return self._backoff.remaining(self._last_account)

    def json_request(self, url: str, method: str = "GET", payload: bytes | None = None, headers: dict[str, str] | None = None,
                     timeout: int = 25, *, credentials: tuple[int, str] | None = None) -> dict[str, Any]:
        account_id, cookie = credentials if credentials is not None else self._credentials()
        cookie = (headers or {}).get("Cookie", cookie).strip()
        account = self._backoff.account_key(account_id, cookie)
        self._last_account = account
        self._backoff.guard(account)
        request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*", "Referer": "https://live.bilibili.com/"}
        if cookie:
            request_headers["Cookie"] = cookie
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(url, data=payload, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                self._backoff.response(account, exc.code, exc.headers.get("Retry-After", "") if exc.headers else "")
                body = exc.read(500).decode("utf-8", errors="replace")
            finally:
                exc.close()
            raise RuntimeError(f"Bilibili HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"网络请求失败: {exc.reason}") from exc

        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise RuntimeError("Bilibili 返回了非 JSON 数据") from exc
        if not isinstance(data, dict):
            raise RuntimeError("Bilibili 返回格式异常")
        if int(data.get("code", 0) or 0) == -352:
            self._backoff.response(account, -352)
        return data

    def room_info(self, room_id: str) -> dict[str, Any]:
        query = urllib.parse.urlencode({"room_id": room_id})
        response = self.json_request(f"https://api.live.bilibili.com/room/v1/Room/get_info?{query}")
        if int(response.get("code", -1)) != 0:
            raise RuntimeError(str(response.get("message") or f"房间接口错误 {response.get('code')}"))
        data = response.get("data") or {}
        if not isinstance(data, dict):
            raise RuntimeError("房间信息格式异常")
        return {
            "room_id": str(data.get("room_id") or room_id),
            "title": str(data.get("title") or data.get("description") or room_id),
            "live_status": int(data.get("live_status") or 0) == 1,
            "uid": str(data.get("uid") or ""),
            "cover": str(data.get("user_cover") or data.get("keyframe") or ""),
            "live_time": str(data.get("live_time") or ""),
        }

    @staticmethod
    def _stream_candidates(data: Any) -> list[str]:
        candidates: list[str] = []
        if isinstance(data, dict):
            base_url = data.get("base_url")
            url_info = data.get("url_info")
            if isinstance(base_url, str) and base_url and isinstance(url_info, list):
                for info in url_info:
                    if not isinstance(info, dict):
                        continue
                    host = str(info.get("host") or "")
                    extra = str(info.get("extra") or "")
                    if host.startswith("//"):
                        host = "https:" + host
                    if host and not host.endswith("/") and not base_url.startswith("/"):
                        host += "/"
                    candidate = f"{host}{base_url}{extra}"
                    if candidate.startswith(("http://", "https://")):
                        candidates.append(candidate)
            for value in data.values():
                candidates.extend(BilibiliClient._stream_candidates(value))
        elif isinstance(data, list):
            for value in data:
                candidates.extend(BilibiliClient._stream_candidates(value))
        return list(dict.fromkeys(candidates))

    @staticmethod
    def _stream_candidate(data: Any) -> str | None:
        candidates = BilibiliClient._stream_candidates(data)
        return candidates[0] if candidates else None

    def stream_urls(self, room_id: str) -> list[str]:
        params = {
            "room_id": room_id,
            "protocol": "0,1",
            "format": "0,1,2",
            "codec": "0,1",
            "qn": "10000",
            "platform": "h5",
        }
        response = self.json_request("https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo?" + urllib.parse.urlencode(params))
        if int(response.get("code", -1)) != 0:
            raise RuntimeError(str(response.get("message") or f"播放地址接口错误 {response.get('code')}"))
        candidates = self._stream_candidates(response.get("data"))
        if candidates:
            return candidates
        data = response.get("data") or {}
        if isinstance(data, dict):
            for key in ("play_url", "playurl", "url"):
                if isinstance(data.get(key), str) and data[key].startswith("http"):
                    return [data[key]]
            durl = data.get("durl")
            if isinstance(durl, list) and durl and isinstance(durl[0], dict) and durl[0].get("url"):
                return [str(item["url"]) for item in durl if isinstance(item, dict) and item.get("url")]
        raise RuntimeError("没有找到可用的直播流地址")

    def stream_url(self, room_id: str) -> str:
        return self.stream_urls(room_id)[0]

    def check_login(self) -> dict[str, Any]:
        response = self.json_request("https://api.bilibili.com/x/web-interface/nav")
        code = int(response.get("code", -1))
        data = response.get("data") or {}
        return {"ok": code == 0 and bool(isinstance(data, dict) and data.get("isLogin")), "data": data, "code": code, "message": response.get("message", "")}

    def generate_qr_login(self) -> dict[str, str]:
        """Create a Bilibili web QR login session."""
        request = urllib.request.Request("https://passport.bilibili.com/x/passport-login/web/qrcode/generate", headers={"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("获取二维码失败，请检查网络后点击「刷新二维码」。") from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or payload.get("code") != 0 or not isinstance(data.get("qrcode_key"), str) or not data["qrcode_key"] or not isinstance(data.get("url"), str):
            raise RuntimeError("二维码接口返回异常，请稍后刷新重试。")
        return {"url": validate_bilibili_login_url(data["url"]), "qrcode_key": data["qrcode_key"]}

    def poll_qr_login(self, qrcode_key: str, timeout: int = 180, progress: Callable[[str], None] | None = None, cancel: threading.Event | None = None) -> str:
        """Poll a QR session and return a Cookie header on success."""
        key = str(qrcode_key or "").strip()
        if not key:
            raise ValueError("二维码会话为空")
        cancel = cancel or threading.Event()
        progress = progress or (lambda _message: None)
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _QrLoginNoRedirect())
        deadline = time.monotonic() + max(1, min(180, int(timeout)))
        while time.monotonic() < deadline:
            if cancel.is_set():
                raise TaskCancelled("已取消扫码登录")
            query = urllib.parse.urlencode({"qrcode_key": key, "source": "main_web"})
            request = urllib.request.Request("https://passport.bilibili.com/x/passport-login/web/qrcode/poll?" + query, headers={"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"})
            try:
                with opener.open(request, timeout=15) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError("查询扫码状态失败，请检查网络后刷新二维码。") from exc
            if cancel.is_set():
                raise TaskCancelled("已取消扫码登录")
            data = payload.get("data") if isinstance(payload, dict) else {}
            if not isinstance(payload, dict) or not isinstance(data, dict) or payload.get("code") != 0:
                raise RuntimeError("扫码接口返回异常，请刷新二维码。")
            code = data.get("code")
            if code == 0:
                return self._complete_qr_login(jar, opener, str(data.get("url") or ""), cancel)
            if code == 86038:
                raise RuntimeError("二维码已过期，请点击「刷新二维码」。")
            status_message = {86101: "请使用 Bilibili App 扫描二维码登录", 86090: "已扫码，请在手机上确认登录"}.get(code)
            if not status_message:
                raise RuntimeError("扫码登录未完成，请刷新二维码重试。")
            progress(status_message)
            if cancel.wait(min(2, max(0, deadline - time.monotonic()))):
                raise TaskCancelled("已取消扫码登录")
        raise RuntimeError("二维码已过期，请点击「刷新二维码」。")

    @staticmethod
    def _complete_qr_login(jar: http.cookiejar.CookieJar, opener: Any, url: str, cancel: threading.Event) -> str:
        for hop in range(6):
            if cancel.is_set():
                raise TaskCancelled("已取消扫码登录")
            cookie = "; ".join(f"{item.name}={item.value}" for item in jar if not item.is_expired())
            try:
                bilibili_login_uid(cookie)
                return cookie
            except ValueError:
                pass
            if not url or hop == 5:
                raise RuntimeError("登录信息不完整，请刷新二维码重新登录。")
            url = validate_bilibili_login_url(url)
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Referer": "https://passport.bilibili.com/"})
            try:
                try:
                    response = opener.open(request, timeout=15)
                except urllib.error.HTTPError as exc:
                    if exc.code not in (301, 302, 303, 307, 308):
                        exc.close()
                        raise
                    response = exc
                with response:
                    location = response.headers.get("Location", "")
                    url = urllib.parse.urljoin(url, location) if location else ""
            except OSError as exc:
                raise RuntimeError("获取登录信息失败，请检查网络后重新扫码。") from exc
        raise RuntimeError("登录跳转过多，请刷新二维码。")

    def discover_replays(self, uid: str, page: int = 1, page_size: int = 30) -> list[dict[str, Any]]:
        """Read replay collections, never the uploader's ordinary submissions."""
        clean_uid = str(uid or "").strip()
        if not re.fullmatch(r"\d+", clean_uid):
            raise ValueError("主播 UID 必须是数字")
        page = max(1, int(page))
        page_size = max(1, min(50, int(page_size)))

        def request(path: str, params: dict[str, Any]) -> dict[str, Any]:
            response = self.json_request(
                "https://api.bilibili.com/" + path + "?" + urllib.parse.urlencode(params),
                headers={"Referer": f"https://space.bilibili.com/{clean_uid}/"}, timeout=30,
            )
            if int(response.get("code", -1)) != 0:
                raise RuntimeError(str(response.get("message") or f"回放发现失败 code={response.get('code')}"))
            data = response.get("data")
            if not isinstance(data, dict):
                raise RuntimeError("回放列表返回格式异常")
            return data

        collections = []
        number = 1
        while True:
            data = request("x/polymer/web-space/seasons_series_list", {"mid": clean_uid, "page_num": number, "page_size": 20})
            listing = data.get("items_lists")
            if not isinstance(listing, dict):
                raise RuntimeError("回放合集列表返回格式异常")
            for kind in ("series", "seasons"):
                for entry in listing.get(kind + "_list") or []:
                    meta = entry.get("meta") or {}
                    # Only explicitly named replay collections qualify; unusual names can use replay_source.
                    if re.search(r"直播回放|直播录像|录播|錄播|直播錄影", str(meta.get("name") or "")):
                        collections.append((kind, meta))
            if number * 20 >= int((listing.get("page") or {}).get("total") or 0):
                break
            number += 1
        if not collections:
            raise RuntimeError("未找到直播回放系列或合集，请在「主播配置 → 回放来源」填写回放列表链接。")
        values = []
        # Fetch enough of each collection to merge by publish time before applying the requested page.
        for kind, meta in collections:
            for number in range(1, (page * page_size + 29) // 30 + 1):
                if kind == "series":
                    data = request("x/series/archives", {"mid": clean_uid, "series_id": meta["series_id"], "only_normal": "true", "sort": "desc", "pn": number, "ps": 30})
                else:
                    data = request("x/polymer/web-space/seasons_archives_list", {"mid": clean_uid, "season_id": meta["season_id"], "sort_reverse": "false", "page_num": number, "page_size": 30})
                archives = data.get("archives")
                if not isinstance(archives, list):
                    raise RuntimeError("回放视频列表返回格式异常")
                values.extend(archives)
                if len(archives) < 30:
                    break
        result: list[dict[str, Any]] = []
        if isinstance(values, list):
            for item in values:
                if not isinstance(item, dict):
                    continue
                bvid = str(item.get("bvid") or "").strip()
                if not bvid:
                    continue
                result.append(
                    {
                        "id": bvid,
                        "bvid": bvid,
                        "source_liver_uid": clean_uid,
                        "title": re.sub(r"<[^>]+>", "", str(item.get("title") or "")).strip(),
                        "url": "https://www.bilibili.com/video/" + bvid,
                        "created_at": item.get("created") or item.get("pubdate") or "",
                        "length": format_seconds(float(item.get("duration") or 0)),
                        "cover": str(item.get("pic") or ""),
                        "description": str(item.get("description") or ""),
                    }
                )
        unique = {item["bvid"]: item for item in result}
        result = sorted(unique.values(), key=lambda item: int(item["created_at"] or 0), reverse=True)
        return result[(page - 1) * page_size:page * page_size]

    def discover_replays_by_room(self, room_id: str, page: int = 1, page_size: int = 30) -> list[dict[str, Any]]:
        info = self.room_info(str(room_id))
        uid = str(info.get("uid") or "")
        if not uid:
            raise RuntimeError("无法从直播间获取主播 UID")
        return self.discover_replays(uid, page, page_size)

    def danmaku_info(self, room_id: str) -> dict[str, Any]:
        """Return the token and candidate WebSocket hosts for a live room."""
        # Bind the token and auth UID to one Cookie snapshot, even if the
        # selected account changes while the HTTP request is in flight.
        credentials = self._credentials()
        cookie = credentials[1].strip()
        values = parse_cookie(cookie)
        uid = 0
        if values.get("SESSDATA"):
            if not re.fullmatch(r"[1-9]\d*", values.get("DedeUserID", "")):
                raise RuntimeError("弹幕登录信息缺少有效 UID，请在「账号」页重新登录")
            uid = int(values["DedeUserID"])
        # The older config endpoint remains public and avoids the -352 risk
        # check now applied to getDanmuInfo for unsigned browser requests.
        query = urllib.parse.urlencode({"room_id": room_id, "platform": "pc", "player": "web"})
        response = self.json_request(f"https://api.live.bilibili.com/room/v1/Danmu/getConf?{query}", credentials=credentials)
        if int(response.get("code", -1)) != 0:
            raise RuntimeError(str(response.get("message") or f"弹幕接口错误 {response.get('code')}"))
        data = response.get("data") or {}
        if not isinstance(data, dict) or not str(data.get("token") or ""):
            raise RuntimeError("弹幕接口没有返回连接令牌")
        hosts = data.get("host_server_list") or data.get("host_list")
        if not isinstance(hosts, list):
            hosts = []
        return {"token": str(data["token"]), "hosts": hosts, "uid": uid, "buvid": values.get("buvid3", "")}

    def danmaku_history(self, room_id: str) -> list[dict[str, Any]]:
        """Fetch the recent history as a dependency-free fallback for WebSocket."""
        query = urllib.parse.urlencode({"roomid": room_id})
        response = self.json_request(f"https://api.live.bilibili.com/xlive/web-room/v1/dM/gethistory?{query}", timeout=10)
        if int(response.get("code", -1)) != 0:
            raise RuntimeError(str(response.get("message") or f"历史弹幕接口错误 {response.get('code')}"))
        data = response.get("data") or {}
        rows = data.get("room") if isinstance(data, dict) else data
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
