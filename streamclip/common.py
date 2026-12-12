"""Shared media, file and runtime helpers."""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import logging
import math
import os
import platform
import re
import shutil
import struct
import sys
import tempfile
import time
from app_updates import VERSION
from streamclip import recording_files
from streamclip.recording_files import recording_sidecar
from streamclip.states import ClipReview
from contextlib import contextmanager
from datetime import datetime, UTC
from pathlib import Path
from streamclip.config import Settings
from PIL import Image
from typing import Any
from collections.abc import Iterable


try:
    import brotli as _brotli
except Exception:  # pragma: no cover - optional; zlib packets remain supported
    _brotli = None


APP_NAME = "StreamClip"
USER_AGENT = f"StreamClip/{VERSION}"
ASR_AUDIO_TIMELINE_VERSION = 1


# DashScope exposes two different asynchronous request contracts.  Keep the
# names separate: treating Qwen3 as Qwen-Audio silently produces a 400 because
# Qwen3 expects ``input.file_url`` (singular).
QWEN3_FILETRANS_MODEL = "qwen3-asr-flash-filetrans"
QWEN_AUDIO_FILETRANS_MODEL = "qwen-audio-3.0-asr-flash-filetrans"


# Backwards-compatible internal name used by older settings/self-checks.
QWEN_FILETRANS_MODEL = QWEN_AUDIO_FILETRANS_MODEL
SENSEVOICE_MODEL = "sensevoice-v1"
FONT_FILE_SUFFIXES = {".ttf", ".otf", ".ttc", ".otc"}
FILTER_PATH_ALIAS_RE = re.compile(r"[';,\[\]\r\n%#&=]")
CLIP_RENDER_VERSION = 7
# Stacked V-circle covers use up to four short lines; the measured reference grid keeps two.
COVER_MAX_LINES = 4
CLIP_REVIEW_STATES = set(ClipReview)
HARD_REVIEW_FLAGS = {
    "do_not_publish",
    "privacy",
    "health_or_sensitive",
    "copyright_restricted",
    "source_missing",
    "fact_evidence_missing",
    "editorial_required",
}
REVIEW_FLAG_LABELS = {
    "do_not_publish": "拒绝传播语境",
    "privacy": "隐私或联系方式",
    "health_or_sensitive": "健康或敏感内容",
    "copyright_review": "版权内容待核验",
    "copyright_restricted": "明确禁止转载的内容",
    "music_content": "包含音乐，请确认来源授权",
    "source_missing": "来源信息不完整",
    "fact_evidence_missing": "字幕事实证据不足",
    "editorial_required": "尚未经过事件选题与标题编辑",
    "duration_outside_soft_range": "时长超出建议范围",
}


def normalize_hex_color(value: Any, default: str) -> str:
    """Return a strict #RRGGBB color accepted by FFmpeg and Tk."""
    text = str(value or "").strip().upper()
    if re.fullmatch(r"#[0-9A-F]{6}", text):
        return text
    if re.fullmatch(r"[0-9A-F]{6}", text):
        return "#" + text
    return default


def normalize_font_name(value: Any, default: str = "Microsoft YaHei") -> str:
    """Reject ASS separators and filter syntax from an untrusted font name."""
    text = " ".join(str(value or "").split()).strip()
    if not text or len(text) > 80 or any(ord(character) < 32 or ord(character) == 127 for character in text) or re.search(r"[,;:'\\=\[\]\r\n]", text):
        return default
    return text


def font_family_name(path: Path) -> str:
    """Read the preferred family name from an OpenType/TrueType font."""
    try:
        size = path.stat().st_size
        if size <= 0 or size > 256 * 1024 * 1024:
            return ""
        payload = path.read_bytes()
        if len(payload) < 12:
            return ""
        font_offset = 0
        if payload[:4] == b"ttcf":
            if len(payload) < 16 or struct.unpack_from(">I", payload, 8)[0] < 1:
                return ""
            font_offset = struct.unpack_from(">I", payload, 12)[0]
        if font_offset + 12 > len(payload) or payload[font_offset : font_offset + 4] not in {b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"}:
            return ""
        table_count = struct.unpack_from(">H", payload, font_offset + 4)[0]
        name_offset = -1
        name_length = 0
        for index in range(table_count):
            record_offset = font_offset + 12 + index * 16
            if record_offset + 16 > len(payload):
                return ""
            if payload[record_offset : record_offset + 4] == b"name":
                name_offset, name_length = struct.unpack_from(">II", payload, record_offset + 8)
                break
        if name_offset < 0 or name_offset + name_length > len(payload) or name_length < 6:
            return ""
        record_count, strings_offset = struct.unpack_from(">HH", payload, name_offset + 2)
        candidates: list[tuple[int, str]] = []
        for index in range(record_count):
            record_offset = name_offset + 6 + index * 12
            if record_offset + 12 > name_offset + name_length:
                break
            platform_id, _encoding_id, language_id, name_id, length, offset = struct.unpack_from(">HHHHHH", payload, record_offset)
            if name_id not in {1, 16} or length <= 0:
                continue
            value_offset = name_offset + strings_offset + offset
            if value_offset < name_offset or value_offset + length > name_offset + name_length:
                continue
            raw = payload[value_offset : value_offset + length]
            try:
                decoded = raw.decode("utf-16-be" if platform_id in {0, 3} else "mac_roman")
            except UnicodeDecodeError:
                continue
            family = normalize_font_name(decoded.replace("\x00", ""), "")
            if not family:
                continue
            score = (20 if name_id == 16 else 0) + (10 if platform_id in {0, 3} else 0) + (5 if language_id in {0, 0x0409} else 0)
            candidates.append((score, family))
        return max(candidates, default=(0, ""), key=lambda item: item[0])[1]
    except (OSError, OverflowError, struct.error):
        return ""


def ass_color(value: Any, default: str = "#FFFFFF") -> str:
    """Convert #RRGGBB to the &HAABBGGRR order used by libass."""
    color = normalize_hex_color(value, default)
    red, green, blue = color[1:3], color[3:5], color[5:7]
    return f"&H00{blue}{green}{red}"


def ffmpeg_filter_path(path: Path) -> str:
    """Escape a filesystem path for a quoted FFmpeg filter option."""
    return path.resolve().as_posix().replace("'", r"\'").replace(":", r"\:")


def text_display_units(value: str) -> float:
    return sum(0.55 if ord(character) < 128 else 1.0 for character in value)


def split_cover_text(value: str, max_lines: int = 2) -> list[str]:
    """Keep explicit cover lines; otherwise split a scene and its main hook."""
    try:
        max_lines = max(1, min(8, int(max_lines)))
    except (TypeError, ValueError, OverflowError):
        max_lines = 2
    explicit = [" ".join(line.split()) for line in str(value or "").splitlines() if line.strip()]
    if len(explicit) > 1:
        if len(explicit) <= max_lines:
            return explicit
        return explicit[:max_lines - 1] + [" ".join(explicit[max_lines - 1:])]
    text = explicit[0] if explicit else ""
    if not text:
        return []
    total = text_display_units(text)
    line_count = max(1, min(max_lines, int(math.ceil(total / 8.0))))
    if line_count == 1:
        return [text]
    lines: list[str] = []
    remaining = text
    # A cover can shrink to one line; an arbitrary character split can break a name.
    boundaries = re.compile(r"[，。！？；：、,.!?;: ]+|[呢吧啊呀嘛啦](?!$)|(?=但是|可是|结果|原来|竟然|居然|为什么|怎么|这|那)")
    for line_index in range(line_count - 1):
        width = text_display_units(remaining)
        target = width / (line_count - line_index)
        choices = [m.end() for m in boundaries.finditer(remaining) if 0 < m.end() < len(remaining)]
        if not choices:
            break
        split_at = min(choices, key=lambda i: abs(text_display_units(remaining[:i]) - target))
        line = remaining[:split_at].strip()
        if not line:
            break
        lines.append(line)
        remaining = remaining[split_at:].strip()
    if remaining:
        lines.append(remaining)
    return lines


class TaskCancelled(RuntimeError):
    """Raised by a worker after a persisted task cancellation request."""


def validate_cover(path: Path | None) -> None:
    if path is None or not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("封面缺失，请重新生成封面后再投稿")
    try:
        with Image.open(path) as cover:
            if cover.width < 320 or cover.height < 180:
                raise ValueError("封面尺寸过小")
            cover.verify()
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"封面损坏或尺寸无效：{exc}") from exc


def _local_secret_key() -> bytes:
    """Legacy v1 reader only; public machine/user names are NOT a secret."""
    seed = "|".join((getpass.getuser(), platform.node(), str(runtime_root()))).encode("utf-8", "replace")
    return hashlib.sha256(seed).digest()


def _dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    """Use the current Windows user's protected key, never a derived password."""
    if os.name != "nt":
        raise RuntimeError("凭证保护需要 Windows 10/11，未保存任何明文凭证。")
    import ctypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(Blob)]
    operation.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    result = Blob()
    # CRYPTPROTECT_UI_FORBIDDEN; deliberately omit CRYPTPROTECT_LOCAL_MACHINE.
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError(ctypes.get_last_error(), "Windows 凭证保护失败")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def encrypt_secret(value: str) -> str:
    """Protect API keys and login credentials without a plaintext fallback."""
    plain = str(value or "").encode("utf-8")
    return "dpapi:" + base64.b64encode(_dpapi(plain)).decode("ascii") if plain else ""


def encrypt_cookie(value: str) -> str:
    return encrypt_secret(value)


def decrypt_cookie(value: str) -> str:
    """Decrypt values written by :func:`encrypt_cookie`; invalid data is blank."""
    text = str(value or "")
    if not text:
        return ""
    if text.startswith("dpapi:"):
        try:
            return _dpapi(base64.b64decode(text[6:], validate=True), decrypt=True).decode("utf-8")
        except (OSError, RuntimeError, ValueError, UnicodeDecodeError):
            return ""
    if not text.startswith("v1:"):
        # A legacy account may have been stored as plain text.  The migration
        # path accepts it once and callers can rewrite it encrypted.
        return text
    try:
        payload = base64.urlsafe_b64decode(text[3:].encode("ascii"))
        if len(payload) < 32:
            return ""
        nonce, cipher, tag = payload[:16], payload[16:-16], payload[-16:]
        key = _local_secret_key()
        expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            return ""
        stream = bytearray()
        counter = 0
        while len(stream) < len(cipher):
            stream.extend(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
            counter += 1
        plaintext = bytes(left ^ right for left, right in zip(cipher, stream, strict=False)).decode("utf-8")
        logging.warning("已读取旧版 v1 登录凭证，本机配置和账号库将迁移至 Windows DPAPI。")
        return plaintext
    except (ValueError, TypeError, UnicodeDecodeError, base64.binascii.Error):
        return ""


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            chunk = source.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def runtime_root() -> Path:
    """Return the directory beside the script or the frozen executable."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def now_text() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def safe_filename(value: str, max_length: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", value.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return (cleaned or "未命名")[:max_length]


def render_filename(value: str, max_length: int = 80) -> str:
    """Make a generated media filename safe for FFmpeg URL/filter parsing."""
    return re.sub(r"[';,\[\]%#&=]", "_", safe_filename(value, max_length))


def format_seconds(value: float | int | None) -> str:
    seconds = max(0, int(round(float(value or 0))))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_task_id(task_id: int | str) -> str:
    """Format a task ID as a 1..100 suffix with a bijective base-26 letter prefix."""
    value = int(task_id)
    if value <= 100:
        return str(value)
    prefix_index, suffix = divmod(value - 1, 100)
    letters = []
    while prefix_index:
        prefix_index, remainder = divmod(prefix_index - 1, 26)
        letters.append(chr(ord("a") + remainder))
    return "".join(reversed(letters)) + str(suffix + 1)


def parse_timecode(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        raise ValueError("时间为空")
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    parts = text.replace(",", ".").split(":")
    if len(parts) == 2:
        minutes, seconds = parts
        return float(minutes) * 60 + float(seconds)
    if len(parts) == 3:
        hours, minutes, seconds = parts
        return float(hours) * 3600 + float(minutes) * 60 + float(seconds)
    raise ValueError(f"无法识别时间: {value}")


def validate_range(start: Any, end: Any, duration: float | None = None) -> tuple[float, float]:
    start_value = parse_timecode(start)
    end_value = parse_timecode(end)
    if not math.isfinite(start_value) or not math.isfinite(end_value):
        raise ValueError("时间必须是有限数字")
    if start_value < 0 or end_value <= start_value:
        raise ValueError("结束时间必须大于开始时间")
    if duration is not None and end_value > duration + 0.25:
        raise ValueError(f"时间超出录播长度（{format_seconds(duration)}）")
    if end_value - start_value < 1.0:
        raise ValueError("切片长度至少为 1 秒")
    return start_value, end_value


def parse_cookie(cookie: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in cookie.split(";"):
        if "=" not in item:
            continue
        key, value = item.strip().split("=", 1)
        if key:
            result[key] = value
    return result


def write_json_atomic(path: Path, payload: Any) -> Path:
    """Write a review/publish artifact without exposing a half-written file."""
    return write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2))


@contextmanager
def atomic_output(destination: Path) -> Iterable[Path]:
    """Keep each writer's staging file on the destination volume."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=destination.parent, prefix=destination.name + ".", suffix=".partial")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            yield temporary
            os.fsync(handle.fileno())
        # Windows may transiently deny simultaneous replaces of the same name.
        for attempt in range(7):
            try:
                os.replace(temporary, destination)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 6:
                    raise
                time.sleep(0.005 * 2**attempt)
    finally:
        temporary.unlink(missing_ok=True)


def write_text_atomic(path: Path, text: str) -> Path:
    destination = Path(path)
    with atomic_output(destination) as temporary:
        temporary.write_text(text, encoding="utf-8")
    return destination


def export_static_recap_bundle(
    recording: dict[str, Any],
    destination: Path,
    clips: list[dict[str, Any]] | None = None,
) -> Path:
    """Export a portable ``streams.json + highlights/srt/xml/images`` bundle."""
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=True)
    source = Path(str(recording.get("path") or ""))
    stem = render_filename(str(recording.get("source_id") or recording.get("id") or source.stem or "stream"), 80)
    stream_dir = root / stem
    stream_dir.mkdir(parents=True, exist_ok=True)

    def copy_artifact(path_value: Any, target_name: str) -> str:
        if not path_value:
            return ""
        path = Path(str(path_value))
        if not path.is_absolute() and source.parent:
            path = source.parent / path
        if not path.is_file():
            return ""
        target = stream_dir / target_name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        return str(target.relative_to(root)).replace("\\", "/")

    recap_path = str(recording.get("recap_path") or recording_sidecar(source, ".recap.md"))
    transcript_path = str(recording.get("transcript_path") or recording_sidecar(source, ".transcript.srt"))
    danmaku_path = str(recording.get("danmaku_path") or recording_sidecar(source, ".danmaku.jsonl"))
    package_path = str(recording.get("publish_package_path") or recording_sidecar(source, ".publish.json"))
    highlight_rel = copy_artifact(recap_path, "highlights.md")
    srt_rel = copy_artifact(transcript_path, "stream.srt")
    xml_rel = copy_artifact(danmaku_path, "danmaku.jsonl")
    package_rel = copy_artifact(package_path, "publish.json")
    image_rel: list[str] = []
    for index, clip in enumerate(clips or [], 1):
        if not isinstance(clip, dict):
            continue
        rel = copy_artifact(clip.get("thumbnail_path"), f"images/clip-{index:03d}.jpg")
        if rel:
            image_rel.append(rel)
    started = str(recording.get("started_at") or "")
    ended = str(recording.get("ended_at") or "")
    manifest = {
        "id": str(recording.get("source_id") or recording.get("live_id") or recording.get("id") or stem),
        "title": str(recording.get("title") or stem),
        "start": started,
        "end": ended,
        "duration": float(recording.get("duration") or 0.0),
        "source_type": str(recording.get("source_type") or "live"),
        "srt": srt_rel,
        "danmaku": xml_rel,
        "highlights": highlight_rel,
        "publish_package": package_rel,
        "images": image_rel,
    }
    streams_path = root / "streams.json"
    existing: list[dict[str, Any]] = []
    if streams_path.is_file():
        try:
            loaded = json.loads(streams_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = [item for item in loaded if isinstance(item, dict) and str(item.get("id")) != manifest["id"]]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            existing = []
    write_json_atomic(streams_path, existing + [manifest])
    return stream_dir


RENDER_SETTING_FIELDS = (
    "media_profile",
    "render_font_name",
    "render_font_path",
    "subtitle_burn_enabled",
    "subtitle_font_size",
    "subtitle_color",
    "subtitle_outline_color",
    "subtitle_outline_width",
    "subtitle_alignment",
    "subtitle_margin_v",
    "subtitle_margin_l",
    "subtitle_margin_r",
    "cover_text_enabled",
    "cover_font_size",
    "cover_primary_color",
    "cover_accent_color",
    "cover_outline_color",
    "cover_outline_width",
    "cover_shadow_x",
    "cover_shadow_y",
    "cover_position",
)


def asr_timeline_signature(source: Path) -> str:
    info = source.stat()
    folder = recording_files.layout(source.parent) if source.name.startswith("source.") else {}
    identity = folder.get("previous_source") or str(source.resolve())
    payload = [ASR_AUDIO_TIMELINE_VERSION, identity, info.st_size, info.st_mtime_ns]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()


def clip_cover_signature(item: dict[str, Any]) -> str:
    fields = [item.get(key) or "" for key in ("cover_text", "editorial_profile", "cover_text_side")]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


def clip_render_signature(settings: Settings, transcript_path: Path | None = None, *, video_only: bool = False) -> str:
    payload: dict[str, Any] = {name: getattr(settings, name) for name in RENDER_SETTING_FIELDS
                               if not video_only or not name.startswith("cover_")}
    payload["render_version"] = CLIP_RENDER_VERSION
    configured_font = str(getattr(settings, "render_font_path", "") or "").strip()
    if configured_font:
        font_path = Path(os.path.expandvars(configured_font)).expanduser()
        if not font_path.is_absolute():
            font_path = Path(settings.base_dir) / font_path
        try:
            font_info = font_path.stat()
            payload["font_file"] = {"path": str(font_path.resolve()), "size": font_info.st_size, "mtime_ns": font_info.st_mtime_ns}
        except OSError:
            payload["font_file"] = {"path": str(font_path), "missing": True}
    if transcript_path is not None:
        try:
            if transcript_path.is_file():
                info = transcript_path.stat()
                payload["transcript"] = {"path": str(transcript_path.resolve()), "size": info.st_size, "mtime_ns": info.st_mtime_ns}
            else:
                payload["transcript"] = {"path": str(transcript_path), "missing": True}
        except OSError:
            payload["transcript"] = {"path": str(transcript_path), "missing": True}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:20]


def redact_event_message(text: str) -> str:
    value = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,}]+", r"\1<redacted>", text)
    return re.sub(r"(?i)(\b(?:api[_-]?key|SESSDATA|bili_jct|DedeUserID__ckMd5|buvid[34]|access[_-]?key|refresh[_-]?token)\s*[:=]\s*)[^\s;,}&]+",
                  r"\1<redacted>", value)


def _redact_secret(text: Any, secret: str = "") -> str:
    value = str(text or "")
    if secret:
        value = value.replace(secret, "<redacted>")
    return redact_event_message(value)[:1200]
