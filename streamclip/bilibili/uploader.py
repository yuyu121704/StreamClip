"""Video submission and receipt handling."""
from __future__ import annotations

import contextlib
from .client import BilibiliBackoff, BilibiliCooldown

import base64
import hashlib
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
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from streamclip.config import PUBLISH_VISIBILITIES
from typing import Any
from collections.abc import Callable
from streamclip.common import (
    TaskCancelled, USER_AGENT, _redact_secret, encrypt_secret, now_text, parse_cookie, validate_cover,
)


def normalize_publish_visibility(value: Any, default: str = "self") -> str:
    """Normalize the two Bilibili video visibility modes used by this app."""
    raw = str(value or "").strip().lower()
    if raw in {"public", "open", "公开", "所有人可见", "2", "0"}:
        return "public"
    if raw in {"self", "private", "only-self", "私密", "仅自己可见", "自己可见", "1"}:
        return "self"
    return default if default in PUBLISH_VISIBILITIES else "self"


def bilibili_visibility_flag(value: Any) -> int:
    """Return Bilibili's ``is_only_self`` flag for a normalized visibility."""
    return 1 if normalize_publish_visibility(value) == "self" else 0


class SubmissionRejected(RuntimeError):
    """The platform definitively refused submission; an explicit retry is safe."""


class BilibiliUploader:
    @staticmethod
    def submission_fields(title, description, tags, tid, visibility):
        from streamclip.llm.editorial import _normalize_tag_list, clean_publish_title
        return {"title":clean_publish_title(title), "copyright":1, "tid":int(tid),
                "tag":",".join(_normalize_tag_list(tags, limit=10)), "desc":description.strip(),
                "is_only_self":bilibili_visibility_flag(visibility)}

    def __init__(self, cookie_getter: Callable[[], str], *, multipart: str = "", save_multipart: Callable[[str], None] | None = None,
                 account_id: int = 0, backoff: BilibiliBackoff | None = None, on_part_progress: Callable[[int], None] | None = None):
        self.cookie_getter = cookie_getter
        self.multipart = multipart
        self.save_multipart = save_multipart
        self.account_id = account_id
        self.on_part_progress = on_part_progress
        self._backoff = backoff or BilibiliBackoff()

    def _request(self, url: str, method: str = "GET", payload: bytes | None = None, headers: dict[str, str] | None = None, timeout: int = 120, *, cookie: str | None = None) -> tuple[int, dict[str, str], bytes]:
        request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*", "Referer": "https://member.bilibili.com/"}
        cookie = self.cookie_getter().strip() if cookie is None else cookie
        if not cookie:
            raise RuntimeError("尚未登录 Bilibili，请在「账号」页扫码登录。")
        account = self._backoff.account_key(self.account_id, cookie)
        self._backoff.guard(account)
        upos_auth = (headers or {}).get("X-Upos-Auth", "")
        request_headers.update({k: v for k, v in (headers or {}).items() if k != "X-Upos-Auth"})
        request = urllib.request.Request(url, data=payload, headers=request_headers, method=method)
        if upos_auth:
            request.add_unredirected_header("X-Upos-Auth", upos_auth)
        elif urllib.parse.urlsplit(url).netloc == "member.bilibili.com" and url.startswith("https://"):
            request.add_unredirected_header("Cookie", cookie)
        else:
            raise ValueError("未知投稿接口，无法发送账号凭证")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, dict(response.headers.items()), response.read()
        except urllib.error.HTTPError as exc:
            try:
                retry = exc.headers.get("Retry-After", "") if exc.headers else ""
                # An expired UPOS session is local to this upload and must discard its multipart checkpoint.
                if not (upos_auth and exc.code == 403 and not retry):
                    self._backoff.response(account, exc.code, retry)
                detail = _redact_secret(_redact_secret(exc.read(800).decode("utf-8", errors="replace"), cookie), upos_auth)
            finally:
                exc.close()
            raise RuntimeError(f"投稿接口 HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"投稿网络请求失败: {exc.reason}") from exc

    def _json(self, url: str, method: str = "GET", payload: bytes | None = None, headers: dict[str, str] | None = None, timeout: int = 120) -> dict[str, Any]:
        cookie = self.cookie_getter().strip()
        _, _, raw = self._request(url, method, payload, headers, timeout, cookie=cookie)
        try:
            value = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise RuntimeError("投稿接口返回了非 JSON 数据") from exc
        if not isinstance(value, dict):
            raise RuntimeError("投稿接口返回格式异常")
        if str(value.get("code")) == "-352":
            self._backoff.response(self._backoff.account_key(self.account_id, cookie), -352)
        return value

    @staticmethod
    def _upos_url(endpoint: str, uri: str) -> str:
        endpoint = endpoint.strip()
        if endpoint.startswith("//"):
            endpoint = "https:" + endpoint
        if not endpoint.startswith("http://") and not endpoint.startswith("https://"):
            endpoint = "https://" + endpoint
        endpoint = endpoint.rstrip("/")
        parsed = urllib.parse.urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("UPOS 未返回有效的 HTTPS 上传地址")
        path = uri.strip()
        path = re.sub(r"^upos://?", "", path)
        path = "/" + path.lstrip("/")
        return endpoint + path

    def _csrf(self) -> str:
        csrf = parse_cookie(self.cookie_getter()).get("bili_jct", "")
        if not csrf:
            raise RuntimeError("Cookie 中缺少 bili_jct（CSRF）")
        return csrf

    def find_receipt(self, bvid: str = "", cid: int = 0) -> dict[str, Any] | None:
        """Reconcile with creator-center records; a POST timeout is never retried blindly."""
        for page in range(1, 4):
            response = self._json(f"https://member.bilibili.com/x/web/archives?status=all&pn={page}&ps=50", timeout=30)
            if int(response.get("code", -1)) != 0:
                raise RuntimeError(str(response.get("message") or "无法查询稿件审核状态"))
            rows = (response.get("data") or {}).get("arc_audits")
            if not isinstance(rows, list):
                raise RuntimeError("稿件状态接口结构异常")
            for row in rows:
                archive = row.get("Archive") or row.get("archive") or {}
                videos = row.get("Videos") or row.get("videos") or []
                cids = row.get("cid_list") or archive.get("cid_list") or []
                matching_cid = cid and (str(cid) in {str(value) for value in cids} or any(str(video.get("cid")) == str(cid) for video in videos))
                if (bvid and str(archive.get("bvid")) == bvid) or matching_cid:
                    return archive
            if len(rows) < 50:
                break
        return None

    def _new_upload_session(self, filename: str, size: int, binding: list) -> dict:
        pre_url = "https://member.bilibili.com/preupload?" + urllib.parse.urlencode({"name": filename, "r": "upos", "profile": "ugcfx/bup"})
        pre = self._json(pre_url, timeout=60)
        if int(pre.get("code", 0)) != 0:
            raise RuntimeError(str(pre.get("message") or "Bilibili 预上传失败"))
        data = pre.get("data") if isinstance(pre.get("data"), dict) else pre
        endpoint, uri, auth = data.get("endpoint"), data.get("upos_uri") or data.get("uposUri"), data.get("auth")
        biz_id = int(data.get("biz_id") or data.get("bizId") or 0)
        chunk_size = int(data.get("chunk_size") or data.get("chunkSize") or 4 * 1024 * 1024)
        if not all((endpoint, uri, auth, biz_id)) or not 0 < chunk_size <= 64 * 1024 * 1024:
            raise RuntimeError("预上传未返回有效的分片参数")
        base = self._upos_url(endpoint, uri)
        query = urllib.parse.urlencode({"uploads": "", "output": "json", "profile": "ugcfx/bup", "filesize": size, "partsize": chunk_size, "biz_id": biz_id})
        meta = self._json(base + "?" + query, "POST", headers={"X-Upos-Auth": auth})
        upload_id = str(meta.get("upload_id") or meta.get("uploadId") or "")
        if not upload_id:
            raise RuntimeError("分片上传初始化未返回 upload_id")
        return {"binding": binding, "base": base, "auth": auth, "biz_id": biz_id, "chunk_size": chunk_size, "upload_id": upload_id, "parts": {}}

    def _upload_video(self, video: Path, progress: Callable[[str], None]) -> tuple[str, int]:
        from app import decrypt_cookie
        info = video.stat()
        cookie = parse_cookie(self.cookie_getter())
        owner = cookie.get("DedeUserID") or hashlib.sha256(cookie.get("SESSDATA", "").encode()).hexdigest()
        binding = [str(video.resolve()), info.st_size, info.st_mtime_ns, self.account_id, owner]
        state = None
        if isinstance(self.multipart, str) and self.multipart.startswith("dpapi:"):
            with contextlib.suppress(ValueError):
                state = json.loads(decrypt_cookie(self.multipart))
        if not isinstance(state, dict) or state.get("binding") != binding:
            progress("申请 Bilibili 上传地址…")
            state = self._new_upload_session(video.name, info.st_size, binding)
        def persist():
            if self.save_multipart:
                self.save_multipart(encrypt_secret(json.dumps(state, separators=(",", ":"))))
        persist()
        if state.get("filename"):
            return state["filename"], state["biz_id"]
        base, auth = state["base"], state["auth"]
        chunk_size, parts = state["chunk_size"], state["parts"]
        chunks = math.ceil(info.st_size / chunk_size)
        acknowledged = sum(min(chunk_size, info.st_size - (int(i) - 1) * chunk_size) for i in parts)
        if parts:
            progress(f"恢复视频分片上传，已完成 {len(parts)}/{chunks}（{acknowledged * 100 // info.st_size}%）")
        lock = threading.Lock()
        def send(index):
            nonlocal acknowledged
            start = (index - 1) * chunk_size
            length = min(chunk_size, info.st_size - start)
            with video.open("rb") as source:
                source.seek(start)
                chunk = source.read(length)
            if len(chunk) != length or video.stat().st_mtime_ns != info.st_mtime_ns:
                raise RuntimeError("切片已改变，已停止分片上传")
            query = urllib.parse.urlencode({"partNumber": index, "uploadId": state["upload_id"], "chunk": index - 1, "chunks": chunks,
                                            "size": length, "start": start, "end": start + length, "total": info.st_size})
            headers = {"X-Upos-Auth": auth, "Content-Type": "application/octet-stream", "Content-Length": str(length)}
            for attempt in range(3):
                try:
                    status, returned, _ = self._request(base + "?" + query, "PUT", chunk, headers, 300)
                except (RuntimeError, OSError, http.client.HTTPException) as exc:
                    status = getattr(exc.__cause__, "code", None)
                    if isinstance(exc, (TaskCancelled, BilibiliCooldown)) or (status and 400 <= status < 500) or attempt == 2:
                        raise
                else:
                    if 200 <= status < 300:
                        break
                    if 400 <= status < 500 or attempt == 2:
                        raise RuntimeError(f"分片 {index} 上传失败 HTTP {status}")
                time.sleep(2 ** attempt)
            with lock:
                parts[str(index)] = next((str(v).strip('"') for k, v in returned.items() if k.lower() == "etag"), "") or "etag"
                persist()
                acknowledged += length
                percent = acknowledged * 100 // info.st_size
                progress(f"上传视频分片 {len(parts)}/{chunks}（{percent}%）")
                if self.on_part_progress:
                    self.on_part_progress(percent)
        try:
            # Only two buffers are resident. Every acknowledged part commits
            # before the progress callback and before the next part is queued.
            remaining = iter(i for i in range(1, chunks + 1) if str(i) not in parts)
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="upos-part") as pool:
                pending = set()
                try:
                    while True:
                        while len(pending) < 2:
                            index = next(remaining, None)
                            if index is None:
                                break
                            pending.add(pool.submit(send, index))
                        if not pending:
                            break
                        done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for future in done:
                            future.result()
                finally:
                    for future in pending:
                        future.cancel()
            current = video.stat()
            if (current.st_size, current.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                raise RuntimeError("切片已改变，已停止合并分片")
            query = urllib.parse.urlencode({"output": "json", "name": video.name, "profile": "ugcfx/bup", "uploadId": state["upload_id"], "biz_id": state["biz_id"]})
            payload = json.dumps({"parts": [{"partNumber": i, "eTag": parts[str(i)]} for i in range(1, chunks + 1)]}).encode()
            finish = self._json(base + "?" + query, "POST", payload, {"X-Upos-Auth": auth, "Content-Type": "application/json; charset=UTF-8"}, 300)
        except RuntimeError as exc:
            status = getattr(exc.__cause__, "code", None)
            if self.save_multipart and status in {401, 403, 404, 410}:
                self.save_multipart("")
            raise
        if str(finish.get("code", 0)) != "0" or str(finish.get("OK", 1)) != "1":
            reason = str(finish.get("message") or finish.get("error") or finish.get("code") or "合并视频失败")
            if self.save_multipart and any(s in reason.lower() for s in ("nosuchupload", "invaliduploadid", "expiredtoken")):
                self.save_multipart("")
            raise RuntimeError(_redact_secret(reason, auth))
        key = str(finish.get("key") or (finish.get("data") or {}).get("key") or video.name)
        state["filename"] = Path(key).stem or video.stem
        persist()
        return state["filename"], state["biz_id"]

    def upload(
        self,
        video_path: Path,
        title: str,
        description: str,
        tags: str,
        tid: int,
        cover_path: Path | None = None,
        progress: Callable[[str], None] | None = None,
        visibility: str = "self",
        before_submit: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        if not video_path.exists() or video_path.stat().st_size == 0:
            raise RuntimeError("切片文件不存在或为空")
        progress = progress or (lambda _message: None)
        validate_cover(cover_path)
        csrf = self._csrf()
        uploaded_filename, biz_id = self._upload_video(video_path, progress)
        cover_url = ""
        if cover_path and cover_path.exists():
            try:
                progress("上传封面…")
                cover_data = base64.b64encode(cover_path.read_bytes()).decode("ascii")
                if not cover_data.startswith("data:"):
                    cover_data = "data:image/jpeg;base64," + cover_data
                cover_query = urllib.parse.urlencode({"ts": int(time.time() * 1000), "csrf": csrf})
                cover_payload = urllib.parse.urlencode({"csrf": csrf, "cover": cover_data}).encode("utf-8")
                cover_response = self._json("https://member.bilibili.com/x/vu/web/cover/up?" + cover_query, "POST", cover_payload, {"Content-Type": "application/x-www-form-urlencoded"}, 120)
                cover_url = str((cover_response.get("data") or {}).get("url") or "")
                if cover_url.startswith("//"):
                    cover_url = "https:" + cover_url
                elif cover_url.startswith("http://"):
                    cover_url = "https://" + cover_url[7:]
                if int(cover_response.get("code", -1)) != 0 or not cover_url.startswith("https://"):
                    raise RuntimeError(str(cover_response.get("message") or "封面上传未返回有效地址"))
            except Exception as exc:
                raise RuntimeError(f"封面上传失败，未提交稿件：{exc}") from exc
        profile = {
            "videos": [{"title": "1", "filename": uploaded_filename, "desc": "", "cid": biz_id}],
            "cover": cover_url,
            "cover43": None,
            **self.submission_fields(title, description, tags, tid, visibility),
            "desc_format_id": 0,
            "recreate": -1,
            "dynamic": "",
            "interactive": 0,
            "act_reserve_create": 0,
            "no_disturbance": 0,
            "no_reprint": 0,
            "subtitle": {"open": 0, "lan": ""},
            "dolby": 0,
            "lossless_music": 0,
            "up_selection_reply": False,
            "up_close_reply": False,
            "up_close_danmu": False,
            "web_os": 1,
        }
        progress("提交稿件信息…")
        submit_query = urllib.parse.urlencode({"ts": int(time.time()), "csrf": csrf})
        if before_submit:
            checkpoint = {"cid": biz_id, "uploaded_filename": uploaded_filename, "cover_url": cover_url,
                          "visibility": normalize_publish_visibility(visibility), "submitted_at": now_text()}
            before_submit(checkpoint)
            # A risk discovered during transfer may only narrow visibility.
            if bilibili_visibility_flag(checkpoint["visibility"]):
                profile["is_only_self"] = 1
        submit_payload = json.dumps(profile, ensure_ascii=False).encode("utf-8")
        submit = self._json("https://member.bilibili.com/x/vu/web/add/v3?" + submit_query, "POST", submit_payload, {"Content-Type": "application/json; charset=UTF-8"}, 180)
        if not re.fullmatch(r"-?[0-9]+", str(submit.get("code"))):
            raise RuntimeError("投稿响应缺少有效结果码，需核对平台稿件")
        if int(submit["code"]) != 0:
            raise SubmissionRejected(str(submit.get("message") or f"投稿失败 code={submit.get('code')}"))
        data = submit.get("data") or {}
        bvid = ""
        if isinstance(data, dict):
            bvid = str(data.get("bvid") or "")
            if not bvid and isinstance(data.get("bvids"), list) and data["bvids"]:
                bvid = str(data["bvids"][0])
        aid = data.get("aid") if isinstance(data, dict) else ""
        if not bvid:
            raise RuntimeError(f"提交返回缺少 BV 号，需核对平台稿件（AV：{aid or '未知'}）")
        return bvid
