"""Qt 表单字段及保存前校验，未显示的业务配置始终沿用已保存值。"""

import os
from dataclasses import replace
from pathlib import Path

import app as core
from streamclip.asr.local import local_asr_installed
from streamclip.asr.moss_models import moss_asr_installed


def field(key, label, kind="text", choices=None):
    result = {"key": key, "label": label, "kind": kind}
    if choices is not None:
        result["choices"] = [{"value": value, "label": text} for value, text in choices.items()]
    return result


def _settings_field(key):
    spec = core.Settings.__dataclass_fields__[key].metadata
    return field(key, spec["label"], spec["control"], spec["choices"])


SETTINGS_FIELDS = [
    [_settings_field(key) for key in page]
    for page in (
        ("recordings_dir", "clips_dir", "auto_slice", "auto_discover_terms", "keep_asr_intermediates", "publish_visibility"),
        (
            "render_font_name", "render_font_path", "subtitle_burn_enabled", "subtitle_font_size",
            "subtitle_color", "subtitle_outline_color", "subtitle_outline_width", "subtitle_alignment",
            "subtitle_margin_v", "subtitle_margin_l", "subtitle_margin_r", "cover_text_enabled",
            "cover_font_size", "cover_primary_color", "cover_accent_color", "cover_outline_color",
            "cover_outline_width", "cover_shadow_x", "cover_shadow_y", "cover_position",
        ),
        ("transcription_provider", "dashscope_api_key", "dashscope_model", "llm_endpoint", "llm_api_key", "llm_model"),
        ("mcp_enabled", "brave_api_key", "tavily_api_key", "mcp_max_tool_rounds",
         "media_profile", "ffmpeg_path", "ffprobe_path", "notify_recording", "notify_recording_error",
         "notify_upload_done", "notify_login_expired", "notify_low_disk"),
    )
]
ROOM_FIELDS = [field("name", "显示名称"), field("uid", "主播 UID"), field("replay_source", "回放来源（可选）"),
               field("editorial_profile", "编辑风格", "choice", {"": "沿用默认风格", **{key: p["label"] for key, p in core.EDITORIAL_PROFILES.items()}}),
               field("llm_model", "专用模型（可选）"), field("account_id", "录制与下载账号", "account"),
               field("auto_record", "自动录制", "bool"), field("auto_asr", "转写与回顾", "bool"),
               field("auto_slice", "生成切片", "bool"), field("recap_template", "回顾模板（可选）", "multiline")]
UPLOAD_FIELDS = [dict(field("title", "标题"), maxChars=80), field("tags", "标签（逗号分隔）"), field("tid", "投稿分区 ID", "int"), field("description", "简介", "multiline")]


def settings_values(settings):
    return {item["key"]: getattr(settings, item["key"]) for group in SETTINGS_FIELDS for item in group}


def validated_settings(current, values, model_credentials, models, asr_credentials, asr_models):
    settings = replace(current)
    for group in SETTINGS_FIELDS:
        for item in group:
            key, kind = item["key"], item["kind"]
            if key.startswith("dashscope_") and settings.transcription_provider != "dashscope":
                continue  # 隐藏的云端字段沿用已保存的值。
            if key not in values:
                raise ValueError("缺少设置：" + item["label"])
            value = values[key]
            if kind == "bool":
                if not isinstance(value, bool):
                    raise ValueError(item["label"] + "必须为开关值")
            elif kind == "int":
                try:
                    value = int(str(value).strip())
                except ValueError as exc:
                    raise ValueError(item["label"] + "必须为整数") from exc
            elif kind == "choice":
                match = next((choice["value"] for choice in item["choices"] if str(choice["value"]) == str(value)), None)
                if match is None:
                    raise ValueError(item["label"] + "无效")
                value = match
            else:
                value = str(value).strip()
            if kind == "color":
                value = core.normalize_hex_color(value, "")
                if not value:
                    raise ValueError(item["label"] + "必须是 #RRGGBB 格式")
            limits = core.Settings.__dataclass_fields__[key].metadata["limits"]
            if limits:
                low, high = limits
                if value < low or high is not None and value > high:
                    raise ValueError(f"{item['label']} 应在 {low}～{high} 之间")
            setattr(settings, key, value)
    credentials = (settings.llm_endpoint, settings.llm_api_key)
    if settings.llm_api_key and (credentials != model_credentials or not settings.llm_model or settings.llm_model not in models):
        raise ValueError("请先连接当前 AI 接口，并从返回列表选择模型。")
    if settings.transcription_provider == "local" and not local_asr_installed(verify=True):
        raise ValueError("请在“语音与 AI”中先一键部署本地模型，再保存设置。")
    if settings.transcription_provider == "moss" and not moss_asr_installed(verify=True):
        raise ValueError("请在“语音与 AI”中先一键部署 MOSS 本地模型，再保存设置。")
    if settings.transcription_provider == "dashscope":
        if not settings.dashscope_model:
            raise ValueError("请选择 ASR 识别模型。")
        settings.dashscope_model = core.normalize_dashscope_model(settings.dashscope_model)
        known_models = {core.normalize_dashscope_model(current.dashscope_model), core.DEFAULT_DASHSCOPE_MODEL}
        if settings.dashscope_model not in known_models and (
            settings.dashscope_api_key != asr_credentials or settings.dashscope_model not in asr_models
            or not core.is_dashscope_filetrans_model(settings.dashscope_model)
        ):
            raise ValueError("请先加载当前 Key 的 ASR 模型，并从返回列表选择识别模型。")
    if settings.llm_endpoint:
        settings.llm_endpoint = core.normalize_llm_endpoint(settings.llm_endpoint)
    if settings.llm_api_key:
        settings.llm_provider = "openai"
    for key in ("brave_api_key", "tavily_api_key"):
        if any(char.isspace() or ord(char) < 32 for char in getattr(settings, key)):
            raise ValueError("搜索 API Key 不能包含空白或控制字符")
    font_name = core.normalize_font_name(settings.render_font_name, "")
    if not font_name:
        raise ValueError("字体名称为空或包含无效字符")
    if settings.render_font_path:
        font_path = Path(os.path.expandvars(settings.render_font_path)).expanduser()
        if not font_path.is_absolute():
            font_path = settings.data_path / font_path
        if not font_path.is_file() or font_path.suffix.lower() not in core.FONT_FILE_SUFFIXES:
            raise ValueError("字体文件不存在或格式不受支持")
        font_name = core.font_family_name(font_path)
        if not font_name:
            raise ValueError("无法读取字体的家族名称")
    settings.render_font_name = font_name
    settings.ffmpeg_path = settings.ffmpeg_path or "ffmpeg"
    settings.ffprobe_path = settings.ffprobe_path or "ffprobe"
    for key, fallback in (("recordings_dir", "recordings"), ("clips_dir", "clips")):
        folder = core._resolve_storage_dir(settings.base_dir, getattr(settings, key), fallback)
        folder.mkdir(parents=True, exist_ok=True)
        if not folder.is_dir():
            raise ValueError("保存位置必须是文件夹")
        setattr(settings, key, str(folder))
    return settings
