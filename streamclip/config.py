"""Settings schema, versioned upgrades and disk persistence for StreamClip."""

from __future__ import annotations

import base64
import json
import math
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

DEFAULT_DASHSCOPE_ASR_URL = "https://dashscope.aliyuncs.com/api/v1/services/audio/asr/transcription"
DEFAULT_DASHSCOPE_TASKS_URL = "https://dashscope.aliyuncs.com/api/v1/tasks"
DEFAULT_DASHSCOPE_UPLOADS_URL = "https://dashscope.aliyuncs.com/api/v1/uploads"
DEFAULT_DASHSCOPE_MODEL = "fun-asr"
LOCAL_ASR_MODEL = "Paraformer-Large INT8"
MOSS_ASR_MODEL = "MOSS 0.9B Q5"
REFERENCE_FONT_PRESET = "参考封面双字体"
MEDIA_PROFILES = {"memory": "省内存", "balanced": "均衡", "fast": "极速"}
PUBLISH_VISIBILITIES = {
    "public": "公开",
    "self": "私密（仅自己可见）",
}
SUBTITLE_ALIGNMENTS = {
    1: "左下",
    2: "底部居中",
    3: "右下",
    5: "左上",
    6: "顶部居中",
    7: "右上",
    9: "中间居左",
    10: "中间居中",
    11: "中间居右",
}
COVER_POSITIONS = {
    "reference": "参考账号位置",
    "top_left": "左上",
    "top_center": "顶部居中",
    "center": "画面居中",
    "bottom_left": "左下",
    "bottom_center": "底部居中",
}
SECRET_SETTING_FIELDS = ("dashscope_api_key", "llm_api_key", "brave_api_key", "tavily_api_key")


def _resolve_storage_dir(base_dir: str, configured: Any, fallback_name: str) -> Path:
    """Resolve a user-selected media directory, keeping relative paths portable."""
    base = Path(os.path.expandvars(str(base_dir or "."))).expanduser()
    raw = str(configured or "").strip()
    candidate = Path(os.path.expandvars(raw)).expanduser() if raw else base / fallback_name
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return candidate.resolve()
    except OSError:
        return candidate.absolute()


def integer(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _upgrade_subtitles(settings, values):
    defaults = type(settings)()
    # Upgrade untouched defaults. Custom subtitle dimensions were in
    # FFmpeg's 288-line SRT space; convert them to the explicit 720p grid.
    for name, old_default in (
        ("subtitle_font_size", 32),
        ("subtitle_outline_width", 2),
        ("subtitle_margin_v", 36),
        ("subtitle_margin_l", 30),
        ("subtitle_margin_r", 30),
        ("cover_font_size", 68),
        ("cover_outline_width", 6),
        ("cover_shadow_x", 3),
        ("cover_shadow_y", 3),
    ):
        old_value = integer(values.get(name), old_default)
        if old_value == old_default:
            setattr(settings, name, getattr(defaults, name))
        elif name.startswith("subtitle_"):
            setattr(settings, name, (old_value * 5 + 1) // 2)
    for name, old_text in (
        ("cover_accent_color", "#FFD54F"),
        ("cover_outline_color", "#000000"),
        ("cover_position", "top_left"),
    ):
        if str(values.get(name) or old_text).lower() == old_text.lower():
            setattr(settings, name, getattr(defaults, name))


def _upgrade_reference_font(settings, _values):
    from streamclip.common import normalize_font_name

    if not str(settings.render_font_path or "").strip() and normalize_font_name(
        settings.render_font_name
    ).casefold() in {"microsoft yahei", "ms yahei", "微软雅黑"}:
        settings.render_font_name = REFERENCE_FONT_PRESET
    if (
        settings.render_font_name == REFERENCE_FONT_PRESET
        and settings.cover_position == "reference"
        and integer(settings.cover_font_size, 102) == 102
    ):
        settings.cover_font_size = 103


def _upgrade_publishing(settings, _values):
    # Version 11 retired per-installation publishing fields. They are excluded
    # by the field allowlist; the saved auto-submit flag follows auto-slice.
    settings.auto_submit = settings.auto_slice


def _upgrade_shared_visibility(settings, _values):
    # Earlier versions offered public visibility only for manual submissions.
    settings.publish_visibility = "self"


_MIGRATIONS = {
    9: _upgrade_subtitles,
    10: _upgrade_reference_font,
    11: _upgrade_publishing,
    12: _upgrade_shared_visibility,
}


def option(default, group, label="", control="", *, choices=None, limits=None):
    return field(
        default=default,
        metadata={"group": group, "label": label, "control": control, "choices": choices, "limits": limits},
    )


def _normalize_bounds(settings):
    for spec in fields(settings):
        bounds = spec.metadata["limits"]
        if not bounds or not isinstance(spec.default, (int, float)):
            continue
        try:
            number_type = float if isinstance(spec.default, float) else int
            value = number_type(getattr(settings, spec.name))
            if spec.name.startswith("vad_") and not math.isfinite(value):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            value = spec.default
        low, high = bounds
        setattr(settings, spec.name, max(low, min(high, value) if high is not None else value))


@dataclass
class Settings:
    settings_version: int = option(max(_MIGRATIONS), "storage")
    base_dir: str = option("", "storage")
    recordings_dir: str = option("", "storage", "录播保存目录", "folder")
    clips_dir: str = option("", "storage", "切片保存目录", "folder")
    ffmpeg_path: str = option("ffmpeg", "render", "FFmpeg", "file")
    ffprobe_path: str = option("ffprobe", "render", "FFprobe", "file")
    media_profile: str = option("memory", "render", "媒体处理性能模式", "choice", choices=MEDIA_PROFILES)
    yt_dlp_path: str = option("yt-dlp", "recording")
    download_timeout: int = option(1800, "recording", limits=(60, 86400))
    download_retry_count: int = option(3, "recording", limits=(0, 10))
    download_rate_limit: str = option("", "recording")
    poll_interval: int = option(30, "recording", limits=(5, None))
    auto_slice: bool = option(True, "recording", "录播结束后自动转写、总结、切片并投稿", "bool")
    notify_recording: bool = option(True, "recording", "开始录制时通知", "bool")
    notify_recording_error: bool = option(True, "recording", "录制失败时通知", "bool")
    notify_upload_done: bool = option(True, "publish", "投稿完成时通知", "bool")
    notify_login_expired: bool = option(True, "recording", "登录失效时通知", "bool")
    notify_low_disk: bool = option(True, "storage", "磁盘空间不足时通知", "bool")
    auto_submit: bool = option(False, "publish")
    auto_recover_recording: bool = option(True, "recording")
    recover_cooldown: int = option(120, "recording", limits=(10, 3600))
    recover_max_attempts: int = option(3, "recording", limits=(0, 20))
    danmaku_enabled: bool = option(True, "recording")
    danmaku_poll_interval: int = option(5, "recording", limits=(3, None))
    record_retry_count: int = option(3, "recording", limits=(0, 12))
    record_retry_delay: int = option(8, "recording", limits=(2, 120))
    record_stall_seconds: int = option(90, "recording", limits=(20, 900))
    max_highlights: int = option(24, "ai", limits=(1, None))
    max_auto_clips: int = option(0, "ai", limits=(0, None))
    clip_min_duration: int = option(45, "ai", limits=(15, 300))
    clip_target_duration: int = option(150, "ai")
    clip_max_duration: int = option(240, "ai")
    clip_context_before: int = option(12, "ai", limits=(0, 120))
    clip_context_after: int = option(10, "ai", limits=(0, 120))
    candidate_top_fraction: float = option(0.35, "ai", limits=(0.0, 1.0))
    candidate_random_fraction: float = option(0.10, "ai", limits=(0.0, 1.0))
    candidate_random_seed: int = option(0, "ai")
    publish_visibility: str = option(
        "self", "publish", "投稿可见性", "choice", choices=PUBLISH_VISIBILITIES
    )
    render_font_name: str = option(REFERENCE_FONT_PRESET, "render", "字体方案 / 字体名称", "text")
    render_font_path: str = option("", "render", "导入字体文件", "font")
    subtitle_burn_enabled: bool = option(True, "render", "将字幕压入视频画面", "bool")
    subtitle_font_size: int = option(66, "render", "字幕字号（12～240）", "int", limits=(12, 240))
    subtitle_color: str = option("#FFFFFF", "render", "字幕文字颜色", "color")
    subtitle_outline_color: str = option("#000000", "render", "字幕描边颜色", "color")
    subtitle_outline_width: int = option(6, "render", "字幕描边宽度（0～30）", "int", limits=(0, 30))
    subtitle_alignment: int = option(2, "render", "字幕位置", "choice", choices=SUBTITLE_ALIGNMENTS)
    subtitle_margin_v: int = option(24, "render", "字幕垂直边距（0～1250）", "int", limits=(0, 1250))
    subtitle_margin_l: int = option(30, "render", "字幕左边距（0～1250）", "int", limits=(0, 1250))
    subtitle_margin_r: int = option(30, "render", "字幕右边距（0～1250）", "int", limits=(0, 1250))
    cover_text_enabled: bool = option(True, "render", "在封面上绘制短文案", "bool")
    cover_font_size: int = option(103, "render", "封面字号（24～180）", "int", limits=(24, 180))
    cover_primary_color: str = option("#FFFFFF", "render", "封面主色", "color")
    cover_accent_color: str = option("#FEDE33", "render", "封面强调色", "color")
    cover_outline_color: str = option("#0F0C13", "render", "封面描边颜色", "color")
    cover_outline_width: int = option(10, "render", "封面描边宽度（0～20）", "int", limits=(0, 20))
    cover_shadow_x: int = option(6, "render", "水平阴影（-20～20）", "int", limits=(-20, 20))
    cover_shadow_y: int = option(10, "render", "垂直阴影（-20～20）", "int", limits=(-20, 20))
    cover_position: str = option("reference", "render", "封面文字位置", "choice", choices=COVER_POSITIONS)
    transcription_provider: str = option("dashscope", "asr", "语音识别方式", "choice", choices={
        "dashscope": "阿里云识别", "local": f"本地识别 · {LOCAL_ASR_MODEL}",
        "moss": f"本地识别 · {MOSS_ASR_MODEL}", "none": "关闭语音识别",
    })
    dashscope_api_key: str = option("", "asr", "阿里云 ASR Key", "secret")
    dashscope_api_key_env: str = option("DASHSCOPE_API_KEY", "asr")
    dashscope_asr_url: str = option(DEFAULT_DASHSCOPE_ASR_URL, "asr")
    dashscope_tasks_url: str = option(DEFAULT_DASHSCOPE_TASKS_URL, "asr")
    dashscope_uploads_url: str = option(DEFAULT_DASHSCOPE_UPLOADS_URL, "asr")
    dashscope_public_audio_url: str = option("", "asr")
    dashscope_model: str = option(DEFAULT_DASHSCOPE_MODEL, "asr", "ASR 识别模型", "asr_model")
    # Empty hints means model-side language detection.  Comma/space/newline
    # separated hints are sent for Fun-ASR/Paraformer models.
    dashscope_language: str = option("", "asr")
    dashscope_language_hints: str = option("", "asr")
    dashscope_diarization_enabled: bool = option(True, "asr")
    dashscope_audio_event_detection_enabled: bool = option(True, "asr")
    dashscope_speaker_count: int = option(0, "asr")
    dashscope_vocabulary_id: str = option("", "asr")
    dashscope_poll_interval: int = option(5, "asr", limits=(0, 300))
    dashscope_timeout: int = option(3600, "asr", limits=(60, 86400))
    dashscope_retry_count: int = option(3, "asr", limits=(0, 8))
    dashscope_temporary_upload: bool = option(True, "asr")
    audio_type_detection: bool = option(True, "asr")
    audio_type_detector: str = option("auto", "asr")
    # Keep classification metadata for every recording.  These two switches
    # intentionally have different scopes: excluding music from highlights is
    # safe and reversible, while removing it before ASR can hide lyrics or
    # false-positive speech and therefore remains opt-in.
    audio_type_filter_music: bool = option(False, "asr")
    audio_type_filter_asr: bool = option(False, "asr")
    ina_python: str = option("", "asr")
    ina_script: str = option("", "asr")
    audio_type_min_segment: float = option(0.6, "asr", limits=(0.1, 30.0))
    keep_asr_intermediates: bool = option(False, "asr", "保留转写中间文件", "bool")
    vad_enabled: bool = option(False, "asr")
    vad_filter_asr: bool = option(False, "asr")
    vad_noise_db: float = option(-35.0, "asr", limits=(-100.0, -1.0))
    vad_min_silence: float = option(0.8, "asr", limits=(0.1, 30.0))
    vad_padding: float = option(0.15, "asr", limits=(0.0, 5.0))
    llm_endpoint: str = option("https://api.openai.com/v1", "ai", "AI API 地址", "text")
    llm_provider: str = option("openai", "ai")
    llm_api_key: str = option("", "ai", "AI API Key", "secret")
    llm_model: str = option("", "ai", "AI 模型", "model")
    llm_piece_workers: int = option(2, "ai", "同时分析的转写片段数（1～4）", "int", limits=(1, 4))
    anthropic_max_tokens: int = option(4096, "ai", "Anthropic 单次输出上限（256～65536 tokens）", "int", limits=(256, 65536))
    llm_json_mode: str = option("auto", "ai", "OpenAI 兼容接口 JSON 模式", "choice", choices={"auto": "自动识别", "on": "接口支持时启用", "off": "关闭"})
    recap_template: str = option("", "ai")
    auto_discover_terms: bool = option(False, "ai", "录播分析后用 AI 自动提取易错词（额外调用模型）", "bool")
    mcp_enabled: bool = option(False, "ai", "启用联网查词", "bool")
    mcp_max_tool_rounds: int = option(5, "ai", "搜索轮次（1～20）", "int", limits=(1, 20))
    brave_api_key: str = option("", "ai", "Brave API Key", "secret")
    brave_api_key_env: str = option("BRAVE_API_KEY", "ai")
    tavily_api_key: str = option("", "ai", "Tavily API Key", "secret")
    tavily_api_key_env: str = option("TAVILY_API_KEY", "ai")
    bili_cookie: str = option("", "publish")
    bili_cookie_ciphertext: str = option("", "publish")
    download_account_id: int = option(0, "recording", limits=(0, None))
    publish_account_id: int = option(0, "publish", limits=(0, None))
    uploader_uid: str = option("", "publish")
    publish_interval_seconds: int = option(0, "publish", limits=(0, 3600))

    @classmethod
    def load(cls, path: Path) -> Settings:
        from app import decrypt_cookie, write_json_atomic
        from streamclip.common import _dpapi
        from streamclip.asr.dashscope import normalize_dashscope_model, normalize_speaker_count
        from streamclip.bilibili.uploader import normalize_publish_visibility
        from streamclip.common import encrypt_cookie, encrypt_secret, normalize_font_name, normalize_hex_color

        values: dict[str, Any] = {}
        loaded: Any = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    allowed = {field.name for field in fields(cls)}
                    values = {key: value for key, value in loaded.items() if key in allowed}
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                values = {}
        for name in SECRET_SETTING_FIELDS:
            value = str(values.get(name) or "")
            if value.startswith("dpapi:"):
                try:
                    values[name] = _dpapi(base64.b64decode(value[6:], validate=True), decrypt=True).decode(
                        "utf-8"
                    )
                    if not values[name]:
                        raise ValueError("empty protected key")
                except (OSError, RuntimeError, ValueError, UnicodeDecodeError):
                    raise RuntimeError(
                        f"无法解密 {name}。请使用保存它的 Windows 用户和电脑，"
                        "或备份配置后清空该字段并重新填写 Key；原配置未修改。"
                    ) from None
        settings = cls(**values)
        version = integer(values.get("settings_version"), 0)
        for target, migrate in _MIGRATIONS.items():
            if version < target:
                migrate(settings, values)
        settings.settings_version = max(max(_MIGRATIONS), version)
        if not isinstance(settings.media_profile, str) or settings.media_profile not in MEDIA_PROFILES:
            settings.media_profile = "memory"
        settings.transcription_provider = (
            str(settings.transcription_provider or "dashscope").strip().lower() or "dashscope"
        )
        # Keep an explicit local selection offline across restarts.
        if settings.transcription_provider in {"auto", "openai", "在线", "whisper", "aliyun", "阿里云", "云端"}:
            settings.transcription_provider = "dashscope"
        elif settings.transcription_provider == "关闭":
            settings.transcription_provider = "none"
        settings.base_dir = str(settings.base_dir or "")
        if not settings.base_dir:
            settings.base_dir = str(path.parent)
        settings.recordings_dir = str(
            _resolve_storage_dir(settings.base_dir, settings.recordings_dir, "recordings")
        )
        settings.clips_dir = str(_resolve_storage_dir(settings.base_dir, settings.clips_dir, "clips"))
        settings.bili_cookie_ciphertext = str(settings.bili_cookie_ciphertext or "")
        settings.bili_cookie = str(settings.bili_cookie or "")
        migrate_cookie = not settings.bili_cookie and settings.bili_cookie_ciphertext.startswith("v1:")
        if not settings.bili_cookie and settings.bili_cookie_ciphertext:
            settings.bili_cookie = decrypt_cookie(settings.bili_cookie_ciphertext)
        settings.dashscope_api_key = str(settings.dashscope_api_key or "").strip()
        settings.dashscope_api_key_env = (
            str(settings.dashscope_api_key_env or "").strip() or "DASHSCOPE_API_KEY"
        )
        settings.dashscope_asr_url = str(settings.dashscope_asr_url or "").strip() or DEFAULT_DASHSCOPE_ASR_URL
        settings.dashscope_tasks_url = (
            str(settings.dashscope_tasks_url or "").strip() or DEFAULT_DASHSCOPE_TASKS_URL
        )
        settings.dashscope_uploads_url = (
            str(settings.dashscope_uploads_url or "").strip() or DEFAULT_DASHSCOPE_UPLOADS_URL
        )
        settings.dashscope_public_audio_url = str(settings.dashscope_public_audio_url or "").strip()
        settings.dashscope_model = normalize_dashscope_model(settings.dashscope_model)
        settings.dashscope_language = str(settings.dashscope_language or "").strip()
        settings.dashscope_language_hints = str(settings.dashscope_language_hints or "").strip()
        settings.yt_dlp_path = str(settings.yt_dlp_path or "yt-dlp").strip() or "yt-dlp"
        settings.download_rate_limit = str(settings.download_rate_limit or "").strip()
        _normalize_bounds(settings)
        settings.clip_max_duration = max(
            settings.clip_min_duration, min(600, integer(settings.clip_max_duration, 240))
        )
        settings.clip_target_duration = max(
            settings.clip_min_duration,
            min(settings.clip_max_duration, integer(settings.clip_target_duration, 150)),
        )
        settings.candidate_random_seed = integer(settings.candidate_random_seed, 0)
        settings.render_font_name = normalize_font_name(settings.render_font_name, REFERENCE_FONT_PRESET)
        settings.render_font_path = str(settings.render_font_path or "").strip()
        settings.subtitle_alignment = integer(settings.subtitle_alignment, 2)
        if settings.subtitle_alignment not in SUBTITLE_ALIGNMENTS:
            settings.subtitle_alignment = 2
        settings.subtitle_color = normalize_hex_color(settings.subtitle_color, "#FFFFFF")
        settings.subtitle_outline_color = normalize_hex_color(settings.subtitle_outline_color, "#000000")
        settings.cover_primary_color = normalize_hex_color(settings.cover_primary_color, "#FFFFFF")
        settings.cover_accent_color = normalize_hex_color(settings.cover_accent_color, "#FEDE33")
        settings.cover_outline_color = normalize_hex_color(settings.cover_outline_color, "#0F0C13")
        settings.cover_position = str(settings.cover_position or "reference").strip().lower()
        if settings.cover_position not in COVER_POSITIONS:
            settings.cover_position = "reference"
        settings.uploader_uid = str(settings.uploader_uid or "").strip()
        settings.publish_visibility = normalize_publish_visibility(settings.publish_visibility)
        settings.dashscope_speaker_count = normalize_speaker_count(settings.dashscope_speaker_count)
        settings.audio_type_detector = str(settings.audio_type_detector or "auto").strip().lower() or "auto"
        settings.ina_python = str(settings.ina_python or "").strip()
        settings.ina_script = str(settings.ina_script or "").strip()
        for name in (
            "auto_slice",
            "auto_submit",
            "danmaku_enabled",
            "auto_recover_recording",
            "subtitle_burn_enabled",
            "cover_text_enabled",
            "dashscope_diarization_enabled",
            "dashscope_audio_event_detection_enabled",
            "dashscope_temporary_upload",
            "audio_type_detection",
            "audio_type_filter_music",
            "audio_type_filter_asr",
            "keep_asr_intermediates",
            "vad_enabled",
            "vad_filter_asr",
            "mcp_enabled",
            "auto_discover_terms",
        ):
            value = getattr(settings, name)
            if isinstance(value, str):
                setattr(settings, name, value.strip().lower() in {"1", "true", "yes", "on", "是", "开启"})
            else:
                setattr(settings, name, bool(value))
        # The single visible automation switch controls the complete pipeline,
        # including automatic upload.  Keep the legacy field only for config
        # compatibility so old builds cannot reintroduce a second switch.
        settings.auto_submit = settings.auto_slice
        settings.llm_provider = str(settings.llm_provider or "openai").strip().lower() or "openai"
        if settings.llm_json_mode not in ("auto", "on", "off"):
            settings.llm_json_mode = "auto"
        settings.recap_template = str(settings.recap_template or "")
        settings.ensure_dirs(media=False)
        for name in ("brave_api_key", "brave_api_key_env", "tavily_api_key", "tavily_api_key_env"):
            setattr(settings, name, str(getattr(settings, name) or "").strip())
        if isinstance(loaded, dict):
            legacy_keys = [
                name
                for name in SECRET_SETTING_FIELDS
                if loaded.get(name) and not str(loaded[name]).startswith("dpapi:")
            ]
            if legacy_keys or (migrate_cookie and settings.bili_cookie):
                # Migrate only the secrets, preserving unknown fields and all
                # other original values. Encryption must finish before writing.
                migrated = dict(loaded)
                for name in legacy_keys:
                    migrated[name] = encrypt_secret(getattr(settings, name))
                if migrate_cookie and settings.bili_cookie:
                    migrated["bili_cookie_ciphertext"] = encrypt_cookie(settings.bili_cookie)
                write_json_atomic(path, migrated)
                settings.bili_cookie_ciphertext = str(migrated.get("bili_cookie_ciphertext") or "")
        return settings

    def ensure_dirs(self, *, media: bool = True) -> None:
        base = Path(self.base_dir)
        for name in ("models", "fonts", "logs"):
            (base / name).mkdir(parents=True, exist_ok=True)
        if media:
            self.recordings_path.mkdir(parents=True, exist_ok=True)
            self.clips_path.mkdir(parents=True, exist_ok=True)

    def save(self, path: Path) -> None:
        from app import write_json_atomic
        from streamclip.bilibili.uploader import normalize_publish_visibility
        from streamclip.common import encrypt_cookie, encrypt_secret

        self.ensure_dirs()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.recordings_dir = str(self.recordings_path)
        self.clips_dir = str(self.clips_path)
        self.publish_visibility = normalize_publish_visibility(self.publish_visibility)
        self.auto_submit = bool(self.auto_slice)
        payload = asdict(self)
        for name in SECRET_SETTING_FIELDS:
            payload[name] = encrypt_secret(getattr(self, name))
        # Keep the runtime value available to workers/UI while avoiding a
        # plaintext Cookie in config.json.  Older config files are migrated on
        # the first save; the encrypted value is machine/user-bound.
        payload["bili_cookie_ciphertext"] = (
            encrypt_cookie(self.bili_cookie) if self.bili_cookie else self.bili_cookie_ciphertext
        )
        payload["bili_cookie"] = ""
        write_json_atomic(path, payload)

    @property
    def data_path(self) -> Path:
        self.ensure_dirs(media=False)
        return Path(self.base_dir)

    @property
    def recordings_path(self) -> Path:
        return _resolve_storage_dir(self.base_dir, self.recordings_dir, "recordings")

    @property
    def clips_path(self) -> Path:
        return _resolve_storage_dir(self.base_dir, self.clips_dir, "clips")
