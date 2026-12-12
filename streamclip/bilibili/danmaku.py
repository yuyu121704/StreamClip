"""Live and archived danmaku."""
from __future__ import annotations

import contextlib

import base64
import hashlib
import http.client
import http.cookiejar
import io
import json
import math
import os
import re
import socket
import ssl
import struct
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from bisect import bisect_left, bisect_right
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from safe_xml import parse_public_xml
from statistics import median
from streamclip.bilibili.client import BilibiliClient
from typing import Any
from collections.abc import Callable, Iterable
from streamclip.common import USER_AGENT, atomic_output, write_text_atomic


MAX_DANMAKU_XML_BYTES = 32 * 1024 * 1024


def _bilibili_danmaku_events(xml_path: Path, duration: float | None) -> list[dict[str, Any]]:
    from app import MAX_DANMAKU_XML_BYTES
    with xml_path.open("rb") as stream:
        raw = stream.read(MAX_DANMAKU_XML_BYTES + 1)
    if len(raw) > MAX_DANMAKU_XML_BYTES:
        raise ValueError("弹幕 XML 超出大小限制，请拆分后再导入")
    root = parse_public_xml(raw)
    if root.tag != "i":
        raise ValueError("弹幕文件格式错误，请重试导入")
    rows: list[dict[str, Any]] = []
    for item in root.findall("d"):
        fields = item.get("p", "").split(",")
        try:
            offset = float(fields[0])
        except ValueError as exc:
            raise ValueError("弹幕时间格式错误，请重试导入") from exc
        if not math.isfinite(offset):
            raise ValueError("弹幕时间格式错误，请重试导入")
        text = (item.text or "").strip()
        if not text:
            continue
        rows.append({"offset": offset, "text": text, "uid": fields[6] if len(fields) > 6 else "", "id": fields[7] if len(fields) > 7 else "", "source": "bilibili_danmaku"})
    return normalize_danmaku_events(rows, duration)


def _danmaku_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def convert_bilibili_danmaku(xml_path: Path, sidecar: Path, duration: float | None = None) -> int:
    """Import the video's timed XML danmaku, never comment-section timestamps."""
    if not xml_path.is_file():
        raise RuntimeError("未下载到视频弹幕，视频已保留，请在任务页重试导入")
    rows = _bilibili_danmaku_events(xml_path, duration)
    write_text_atomic(sidecar, _danmaku_jsonl(rows))
    return len(rows)


def _bili_packet(body: bytes, operation: int, version: int = 1, sequence: int = 1) -> bytes:
    """Build a Bilibili live protocol packet (network byte order)."""
    header = struct.pack(">IHHII", 16 + len(body), 16, version, operation, sequence)
    return header + body


def iter_bili_packets(payload: bytes) -> Iterable[tuple[int, int, bytes]]:
    """Yield packets, recursively unpacking the zlib/brotli variants Bilibili uses."""
    from app import _brotli
    offset = 0
    size = len(payload)
    while offset + 16 <= size:
        packet_length, header_length, version, operation, _sequence = struct.unpack_from(">IHHII", payload, offset)
        if header_length < 16 or packet_length < header_length or packet_length > size - offset:
            break
        body = payload[offset + header_length : offset + packet_length]
        offset += packet_length
        if version == 2:
            try:
                yield from iter_bili_packets(zlib.decompress(body))
            except zlib.error:
                continue
        elif version == 3:
            if _brotli is None:
                continue
            try:
                yield from iter_bili_packets(_brotli.decompress(body))
            except Exception:
                continue
        else:
            yield version, operation, body


def _text_from_value(value: Any, limit: int = 400) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


def parse_danmaku_message(operation: int, body: bytes) -> dict[str, Any] | None:
    """Extract useful text/user fields from a live protocol message."""
    if operation != 5:
        return None
    try:
        value = json.loads(body.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        return None
    command = ""
    info: Any = None
    if isinstance(value, list) and value:
        command = str(value[0] or "").split(":", 1)[0]
        info = value
    elif isinstance(value, dict):
        command = str(value.get("cmd") or value.get("command") or "").split(":", 1)[0]
        if command == "DANMU_MSG" and isinstance(value.get("info"), list):
            info = value["info"]
        else:
            info = value.get("data") if isinstance(value.get("data"), dict) else value
    if command == "DANMU_MSG" and isinstance(info, list):
        text = _text_from_value(info[1] if len(info) > 1 else "")
        user = info[2] if len(info) > 2 and isinstance(info[2], list) else []
        uid = user[0] if len(user) > 0 else ""
        uname = user[1] if len(user) > 1 else ""
        return {"text": text, "uid": str(uid or ""), "uname": _text_from_value(uname, 80), "kind": "danmu"} if text else None
    if command in {"SUPER_CHAT_MESSAGE", "SUPER_CHAT_MESSAGE_JPN"} and isinstance(info, dict):
        text = _text_from_value(info.get("message") or info.get("text"))
        user_info = info.get("user_info") if isinstance(info.get("user_info"), dict) else {}
        uid = info.get("uid") or user_info.get("uid") or ""
        uname = info.get("uname") or user_info.get("uname") or ""
        return {"text": text, "uid": str(uid or ""), "uname": _text_from_value(uname, 80), "kind": "super_chat"} if text else None
    return None


def _wall_timestamp(value: Any, naive_timezone: Any = UTC) -> float | None:
    if isinstance(value, (int, float)):
        number = float(value)
        return number / 1000.0 if number > 10_000_000_000 else number
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=naive_timezone)
        return parsed.timestamp()
    except ValueError:
        return None


def normalize_danmaku_events(raw: Any, duration: float | None = None) -> list[dict[str, Any]]:
    """Normalize sidecar/API rows into a compact, timestamped event timeline."""
    from streamclip.llm.editorial import _pick
    if isinstance(raw, dict):
        raw = raw.get("events") or raw.get("room") or []
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        offset_value = _pick(item, "offset", "offset_sec", "relative_time", "seconds", "time_sec")
        offset: float | None = None
        if offset_value is not None:
            try:
                offset = float(offset_value)
            except (TypeError, ValueError):
                offset = None
        if offset is None:
            wall = _wall_timestamp(_pick(item, "timestamp", "timeline", "time"))
            started = _wall_timestamp(item.get("started_at"))
            if wall is not None and started is not None:
                offset = wall - started
        if offset is None or not math.isfinite(offset) or offset < -2:
            continue
        if duration is not None and offset > duration + 5:
            continue
        offset = max(0.0, offset)
        text = _text_from_value(_pick(item, "text", "message", "content"))
        if not text:
            continue
        uid = str(_pick(item, "uid", "user_id", "mid", default="") or "")[:80]
        uname = _text_from_value(_pick(item, "uname", "username", "nickname", "user_name", default=""), 80)
        kind = str(item.get("kind") or item.get("type") or "danmu")[:30]
        fingerprint = hashlib.sha1(f"{round(offset, 1)}|{uid}|{text}|{kind}".encode()).hexdigest()
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        result.append({"offset": round(offset, 2), "text": text, "uid": uid, "uname": uname, "kind": kind})
    result.sort(key=lambda event: (event["offset"], event["text"]))
    return result


def _is_xml_danmaku(path: Path) -> bool:
    if path.suffix.lower() == ".xml":
        return True
    with path.open("rb") as handle:
        return handle.read(512).removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<")


def align_live_danmaku(path: Path, starts: list[float], boundaries: list[float], duration: float) -> None:
    """Map the collector clock to concatenated media. Preserve rows in gaps for inspection."""
    if not path.is_file() or not path.stat().st_size:
        return
    ends = [*boundaries, duration]
    if (len(starts) != len(ends)
            or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in (*starts, *ends))
            or any(b <= a for a, b in zip(starts, starts[1:], strict=False))
            or any(b <= a for a, b in zip([0., *boundaries], ends, strict=True))):
        raise ValueError("录播分段起点或时长无效")
    # FFmpeg launch is an estimate of first frame arrival. Correct accumulated gaps
    # without stretching messages to fit variable network buffering within a part.
    with atomic_output(path) as staged, path.open(encoding="utf-8-sig") as src, staged.open("w", encoding="utf-8") as dst:
        for line in src:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or row.get("clock_version") not in (2, 3):
                raise ValueError("检测到非直播采集的弹幕")
            elapsed = row.get("capture_offset", row.get("offset"))
            if type(elapsed) not in (int, float) or not math.isfinite(elapsed):
                raise ValueError("原始弹幕时间无效")
            index = bisect_right(starts, elapsed) - 1
            offset = None
            if index >= 0:
                position = (boundaries[index - 1] if index else 0.) + elapsed - starts[index]
                if position < ends[index]:
                    offset = round(position, 2)
            row.update(clock_version=3, capture_offset=elapsed, offset=offset)
            dst.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_danmaku_sidecar(path: Path, duration: float | None = None, started_at: str = "") -> list[dict[str, Any]]:
    if not path.exists() or not path.is_file():
        return []
    rows: list[Any] = []
    try:
        # Older local imports copied XML verbatim into a file named .danmaku.jsonl.
        if _is_xml_danmaku(path):
            return _bilibili_danmaku_events(path, duration)
        with path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except (OSError, ValueError, ET.ParseError):
        return []
    started = _wall_timestamp(started_at)
    if started is not None:
        # Old polling rows treated Beijing wall time as UTC. Only repair rows
        # whose receive time independently confirms that specific eight-hour error.
        for row in rows:
            if not isinstance(row, dict) or row.get("clock_version"):
                continue
            received = _wall_timestamp(row.get("timestamp"))
            try:
                offset = float(row["offset"])
            except (KeyError, TypeError, ValueError):
                continue
            if received is not None and abs(offset - (received - started) - 28800) < 300:
                row["offset"] = offset - 28800
    return normalize_danmaku_events(rows, duration)


def danmaku_stats(events: list[dict[str, Any]], duration: float, window: float = 30.0) -> dict[str, Any]:
    """Compute density, burst, representative messages, and keyword signals."""
    duration = max(0.0, float(duration or 0))
    window = max(5.0, float(window))
    bucket_count = max(1, int(math.ceil(duration / window))) if duration else 1
    counts = [0] * bucket_count
    normalized = normalize_danmaku_events(events, duration or None)
    for event in normalized:
        index = min(bucket_count - 1, max(0, int(float(event["offset"]) // window)))
        counts[index] += 1
    # Include quiet buckets in the baseline.  Using only positive buckets
    # hides the very burst the scorer is meant to detect in sparse chats.
    baseline_count = float(median(counts)) if counts else 0.0
    peak_count = max(counts) if counts else 0
    peak_indices = [index for index, count in enumerate(counts) if count == peak_count and count > 0]
    unique_users = {event["uid"] for event in normalized if event.get("uid")}
    text_counts = Counter(event["text"].casefold() for event in normalized)
    representatives: list[dict[str, Any]] = []
    for event in normalized:
        text_key = event["text"].casefold()
        count = text_counts[text_key]
        bucket = min(bucket_count - 1, int(float(event["offset"]) // window))
        near_peak = 1.0 if any(abs(bucket - peak) <= 1 for peak in peak_indices) else 0.0
        length_signal = min(1.0, len(event["text"]) / 18.0)
        unique_signal = 1.0 / max(1, count)
        interaction_signal = 1.0 if event.get("kind") == "super_chat" else 0.0
        score = round(0.35 * unique_signal + 0.25 * length_signal + 0.25 * near_peak + 0.15 * interaction_signal, 4)
        representatives.append({**event, "score": score})
    representatives.sort(key=lambda event: (event["score"], len(event["text"])), reverse=True)
    selected_representatives: list[dict[str, Any]] = []
    for event in representatives:
        if any(abs(event["offset"] - old["offset"]) < 4 and event["text"] == old["text"] for old in selected_representatives):
            continue
        selected_representatives.append(event)
        if len(selected_representatives) >= 12:
            break
    keyword_counter: Counter[str] = Counter()
    bucket_keywords: list[Counter[str]] = [Counter() for _ in range(bucket_count)]
    for event in normalized:
        bucket = min(bucket_count - 1, int(float(event["offset"]) // window))
        for token in re.findall(r"[\u4e00-\u9fff]{2,8}|[A-Za-z][A-Za-z0-9_]{2,15}", event["text"]):
            if token not in {"哈哈哈哈", "哈哈", "真的", "这个", "那个", "就是"}:
                keyword_counter[token] += 1
                bucket_keywords[bucket][token] += 1
    topic_windows = [
        {
            "start": round(index * window, 2),
            "end": round(min(duration, (index + 1) * window), 2),
            "count": counts[index],
            "keywords": [word for word, _count in bucket_keywords[index].most_common(5)],
        }
        for index in range(bucket_count)
        if counts[index] or bucket_keywords[index]
    ]
    return {
        "total": len(normalized),
        "unique_users": len(unique_users),
        "duration": round(duration, 2),
        "window_seconds": window,
        "average_per_minute": round(len(normalized) / max(duration / 60.0, 1.0), 2),
        "peak_per_window": peak_count,
        "peak_per_minute": round(peak_count / window * 60.0, 2),
        "baseline_per_window": round(baseline_count, 2),
        "peak_times": [round(index * window + window / 2, 2) for index in peak_indices[:12]],
        "burst_multiplier": round(peak_count / max(1.0, baseline_count), 2),
        "bucket_counts": counts,
        "representatives": selected_representatives,
        "keywords": [{"word": word, "count": count} for word, count in keyword_counter.most_common(12)],
        "topic_windows": topic_windows,
        "_events": normalized,
        "_offsets": [float(event["offset"]) for event in normalized],
    }


def danmaku_window_signal(stats: dict[str, Any], start: float, end: float) -> dict[str, float | int]:
    events = stats.get("_events") if isinstance(stats.get("_events"), list) else []
    offsets = stats.get("_offsets") if isinstance(stats.get("_offsets"), list) else [float(event.get("offset", 0)) for event in events]
    left = bisect_left(offsets, max(0.0, start))
    right = bisect_right(offsets, max(start, end))
    active = events[left:right]
    count = len(active)
    unique = len({str(event.get("uid")) for event in active if event.get("uid")})
    window = max(5.0, float(stats.get("window_seconds") or 30.0))
    first_bucket = max(0, int(max(0.0, start) // window))
    last_bucket = max(first_bucket, int(max(0.0, end - 0.001) // window))
    buckets = stats.get("bucket_counts") if isinstance(stats.get("bucket_counts"), list) else []
    relevant = buckets[first_bucket : min(len(buckets), last_bucket + 1)]
    peak = max(relevant) if relevant else count
    baseline = max(1.0, float(stats.get("baseline_per_window") or 0.0))
    representative = 0.0
    for event in stats.get("representatives", []) if isinstance(stats.get("representatives"), list) else []:
        if start - 5 <= float(event.get("offset", -1)) <= end + 5:
            representative = max(representative, float(event.get("score") or 0.0))
    return {
        "count": count,
        "unique_users": unique,
        "density": count / max(1.0, end - start) * 60.0,
        "peak": int(peak),
        "burst": peak / baseline,
        "unique_ratio": unique / max(1, count),
        "representative": representative,
    }


class DanmakuCollector:
    """Collect live chat into JSONL without making recording depend on it."""

    def __init__(
        self,
        client: BilibiliClient,
        room_id: str,
        output_path: Path,
        started_monotonic: float,
        started_wall: float,
        poll_interval: int,
        emit: Callable[[str], None],
    ):
        self.client = client
        self.room_id = str(room_id)
        self.output_path = output_path
        self.started_monotonic = started_monotonic
        self.started_wall = started_wall
        self.poll_interval = max(3, int(poll_interval))
        self.emit = emit
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self._socket: socket.socket | None = None
        self._ws_buffer = bytearray()
        self._file: Any = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._warned: set[str] = set()

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.output_path.open("a", encoding="utf-8", buffering=1)
        self.thread = threading.Thread(target=self._run, name=f"danmaku-{self.room_id}", daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 5) -> None:
        self.stop_event.set()
        sock = self._socket
        if sock:
            with contextlib.suppress(OSError, TypeError, ValueError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=timeout)
        if self._file and (not self.thread or not self.thread.is_alive()):
            try:
                self._file.flush()
                self._file.close()
            except OSError:
                pass
            self._file = None

    def _warn_once(self, message: str) -> None:
        if message not in self._warned:
            self._warned.add(message)
            self.emit(message)

    def _write(self, event: dict[str, Any]) -> None:
        text = _text_from_value(event.get("text"))
        if not text or not self._file:
            return
        offset = max(0.0, time.monotonic() - self.started_monotonic)
        event = {
            "clock_version": 2,
            "offset": round(float(event.get("offset", offset)), 2),
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "text": text,
            "uid": str(event.get("uid") or "")[:80],
            "uname": _text_from_value(event.get("uname"), 80),
            "kind": str(event.get("kind") or "danmu")[:30],
        }
        fingerprint = hashlib.sha1(f"{round(event['offset'], 1)}|{event['uid']}|{event['text']}|{event['kind']}".encode()).hexdigest()
        if fingerprint in self._seen:
            return
        try:
            self._file.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError as exc:
            self._warn_once(f"弹幕文件写入失败：{exc}")
            return
        self._seen[fingerprint] = None
        # Keep the last 20,000 messages across WebSocket reconnects and polling.
        if len(self._seen) > 20_000:
            self._seen.popitem(last=False)

    @staticmethod
    def _ws_frame(payload: bytes, opcode: int = 2) -> bytes:
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header = bytes([0x80 | opcode, 0x80 | length])
        elif length < 65536:
            header = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack(">H", length)
        else:
            header = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack(">Q", length)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        return header + mask + masked

    def _recv_ws_frame(self, sock: socket.socket) -> tuple[bool, int, bytes] | None:
        # Keep partial headers/payloads across socket timeouts and preserve
        # frames coalesced with the HTTP upgrade or another WebSocket frame.
        buffer = self._ws_buffer
        while True:
            if len(buffer) >= 2:
                first, second = buffer[:2]
                length = second & 0x7F
                header_size = 2 + (2 if length == 126 else 8 if length == 127 else 0)
                if len(buffer) >= header_size:
                    if length >= 126:
                        length = int.from_bytes(buffer[2:header_size], "big")
                    if length > 16 * 1024 * 1024:
                        raise ValueError("WebSocket 帧过大")
                    if first & 0x70 or first & 0x0F not in (0, 1, 2, 8, 9, 10):
                        raise ValueError("WebSocket 帧头无效")
                    if first & 0x08 and (not first & 0x80 or length > 125):
                        raise ValueError("WebSocket 控制帧无效")
                    masked = bool(second & 0x80)
                    payload_start = header_size + (4 if masked else 0)
                    total = payload_start + length
                    if len(buffer) >= total:
                        payload = bytes(buffer[payload_start:total])
                        if masked:
                            mask = buffer[header_size:payload_start]
                            payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
                        del buffer[:total]
                        return bool(first & 0x80), first & 0x0F, payload
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                return None
            if not chunk:
                raise ConnectionError("WebSocket 连接已关闭")
            buffer.extend(chunk)

    def _connect_ws(self, host: str, port: int, secure: bool) -> socket.socket:
        host = host.strip().replace("https://", "").replace("http://", "").rstrip("/")
        raw_host = host.split("/", 1)[0]
        sock = socket.create_connection((raw_host, int(port)), timeout=12)
        self._socket = sock
        self._ws_buffer.clear()
        try:
            if secure:
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=raw_host)
                self._socket = sock
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET /sub HTTP/1.1\r\nHost: {raw_host}:{port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                f"User-Agent: {USER_AGENT}\r\nReferer: https://live.bilibili.com/{self.room_id}\r\n"
                "Sec-WebSocket-Version: 13\r\nOrigin: https://live.bilibili.com\r\n\r\n"
            ).encode("ascii")
            sock.sendall(request)
            response = bytearray()
            while b"\r\n\r\n" not in response:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("WebSocket 握手时连接已关闭")
                response.extend(chunk)
                if len(response) > 65536:
                    raise ConnectionError("WebSocket 握手响应过大")
            head, tail = bytes(response).split(b"\r\n\r\n", 1)
            status, header_bytes = head.split(b"\r\n", 1)
            headers = http.client.parse_headers(io.BytesIO(header_bytes + b"\r\n\r\n"))
            expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
            if (
                status.split()[:2] != [b"HTTP/1.1", b"101"]
                or headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in [value.strip().lower() for value in headers.get("Connection", "").split(",")]
                or headers.get("Sec-WebSocket-Accept", "") != expected
            ):
                raise ConnectionError("WebSocket 握手校验失败")
            self._ws_buffer.extend(tail)
            sock.settimeout(1.0)
            return sock
        except Exception:
            sock.close()
            self._socket = None
            raise

    def _run_websocket(self) -> None:
        from app import _brotli
        info = self.client.danmaku_info(self.room_id)
        token = str(info.get("token") or "")
        hosts = info.get("hosts") if isinstance(info.get("hosts"), list) else []
        candidates: list[tuple[str, int, bool]] = []
        for item in hosts:
            if not isinstance(item, dict):
                continue
            host = str(item.get("host") or "").strip()
            if not host:
                continue
            wss_port = int(item.get("wss_port") or 443)
            candidate = (host, wss_port, True)
            if candidate not in candidates:
                candidates.append(candidate)
        if not candidates:
            raise RuntimeError("弹幕接口没有返回 WebSocket 主机")
        last_error: Exception | None = None
        for host, port, secure in candidates:
            if self.stop_event.is_set():
                return
            sock: socket.socket | None = None
            try:
                sock = self._connect_ws(host, port, secure)
                # Ask for zlib when brotli is unavailable; this keeps the
                # collector dependency-free while still handling compressed packets.
                auth = {"uid": int(info.get("uid") or 0), "roomid": int(self.room_id), "protover": 3 if _brotli is not None else 2, "platform": "web", "type": 2, "key": token, "buvid": str(info.get("buvid") or "")}
                sock.sendall(self._ws_frame(_bili_packet(json.dumps(auth, ensure_ascii=False).encode("utf-8"), 7), 2))
                authenticated = False
                deadline = time.monotonic() + 10
                next_heartbeat = time.monotonic() + 25
                fragments = bytearray()
                fragmented = False
                while not self.stop_event.is_set():
                    now = time.monotonic()
                    if now >= deadline:
                        raise ConnectionError("弹幕心跳响应超时" if authenticated else "弹幕鉴权响应超时")
                    if authenticated and now >= next_heartbeat:
                        sock.sendall(self._ws_frame(_bili_packet(b"", 2), 2))
                        next_heartbeat = now + 25
                    frame = self._recv_ws_frame(sock)
                    if frame is None:
                        continue
                    final, opcode, payload = frame
                    if opcode == 8:
                        code = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else 1005
                        raise ConnectionError(f"WebSocket 收到关闭帧（code={code}）")
                    if opcode == 9:
                        sock.sendall(self._ws_frame(payload, 10))
                        continue
                    if opcode == 0:
                        if not fragmented:
                            raise ValueError("WebSocket 收到无起始帧的分片")
                        fragments.extend(payload)
                    elif opcode == 1 or opcode == 2:
                        if fragmented:
                            raise ValueError("WebSocket 分片尚未结束")
                        fragments = bytearray(payload)
                    else:
                        continue
                    if len(fragments) > 16 * 1024 * 1024:
                        raise ValueError("WebSocket 消息过大")
                    fragmented = not final
                    if fragmented:
                        continue
                    if opcode in (0, 1, 2) and fragments:
                        packet_payload = bytes(fragments)
                        fragments.clear()
                        for _version, operation, body in iter_bili_packets(packet_payload):
                            if operation == 8:
                                try:
                                    reply = json.loads(body)
                                except (ValueError, UnicodeError) as exc:
                                    raise ConnectionError("弹幕鉴权响应无效") from exc
                                code = reply.get("code") if isinstance(reply, dict) else None
                                if type(code) is not int:
                                    raise ConnectionError("弹幕鉴权响应缺少有效状态码")
                                if code != 0:
                                    raise ConnectionError(f"弹幕鉴权失败（code={code}），请检查账号登录状态")
                                authenticated = True
                                deadline = time.monotonic() + 60
                                sock.sendall(self._ws_frame(_bili_packet(b"", 2), 2))
                                next_heartbeat = time.monotonic() + 25
                                self.emit("弹幕实时连接已建立（鉴权成功）")
                                continue
                            if not authenticated:
                                raise ConnectionError("弹幕服务器尚未确认鉴权")
                            if operation == 3:
                                deadline = time.monotonic() + 60
                                continue
                            event = parse_danmaku_message(operation, body)
                            if event:
                                event["offset"] = max(0.0, time.monotonic() - self.started_monotonic)
                                self._write(event)
                return
            except Exception as exc:
                last_error = exc
                if not self.stop_event.is_set():
                    self._warn_once(f"弹幕 WebSocket 暂时不可用：{exc}")
            finally:
                if sock:
                    with contextlib.suppress(OSError):
                        sock.close()
                self._socket = None
        if last_error:
            raise last_error

    def _history_event(self, row: dict[str, Any]) -> dict[str, Any] | None:
        text = _text_from_value(row.get("text") or row.get("message"))
        if not text:
            return None
        timestamp = _wall_timestamp(row.get("timeline") or row.get("timestamp"), timezone(timedelta(hours=8)))
        offset = timestamp - self.started_wall if timestamp is not None else time.monotonic() - self.started_monotonic
        if offset < -5 or offset > 24 * 3600:
            offset = time.monotonic() - self.started_monotonic
        return {"offset": max(0.0, offset), "text": text, "uid": str(row.get("uid") or row.get("user_id") or ""), "uname": _text_from_value(row.get("nickname") or row.get("uname"), 80), "kind": "danmu"}

    def _run_polling(self, seconds: float = 30) -> None:
        self._warn_once("弹幕暂用历史接口轮询，稍后自动重试实时连接")
        deadline = time.monotonic() + seconds
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            try:
                for row in self.client.danmaku_history(self.room_id):
                    event = self._history_event(row)
                    if event:
                        self._write(event)
            except Exception as exc:
                self._warn_once(f"历史弹幕获取失败：{exc}")
            self.stop_event.wait(min(self.poll_interval, max(0.0, deadline - time.monotonic())))

    def _run(self) -> None:
        try:
            while not self.stop_event.is_set():
                try:
                    self._run_websocket()
                except Exception as exc:
                    if not self.stop_event.is_set():
                        self._warn_once(f"弹幕实时连接失败：{exc}")
                        self._run_polling(max(30, self.client._cooldown_remaining()))
        finally:
            sock = self._socket
            if sock:
                with contextlib.suppress(OSError):
                    sock.close()
            self._socket = None
            if self._file:
                try:
                    self._file.close()
                finally:
                    self._file = None
