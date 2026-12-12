# ruff: noqa: F401 - historic app-level imports are the supported compatibility namespace.
from __future__ import annotations

import argparse
import base64
from bisect import bisect_left, bisect_right
import getpass
import hashlib
import http.client
import http.cookiejar
import hmac
import io
import json
import logging
import math
import os
import platform
import queue
import random
import re
import secrets
import shutil
import sqlite3
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import weakref
import xml.etree.ElementTree as ET
from streamclip import recording_files
from streamclip.recording_files import recording_sidecar
from streamclip.states import STATUS_LABELS, ClipReview, ClipState, RecordingState, TaskState, UploadState, transition
from safe_xml import parse_public_xml
import zlib
from collections import Counter, OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from functools import partial
from statistics import median
from pathlib import Path
from streamclip.config import (
    DEFAULT_DASHSCOPE_ASR_URL, DEFAULT_DASHSCOPE_TASKS_URL, DEFAULT_DASHSCOPE_UPLOADS_URL, DEFAULT_DASHSCOPE_MODEL,
    REFERENCE_FONT_PRESET, MEDIA_PROFILES, PUBLISH_VISIBILITIES, SUBTITLE_ALIGNMENTS,
    COVER_POSITIONS, SECRET_SETTING_FIELDS, Settings, _resolve_storage_dir,
)
import qrcode
from hikami_glossary import (
    CATEGORIES, GLOSSARY_GUIDANCE, SEARCH_GUIDANCE, Discoverer, GlossaryStore, SearchTools, extract_suggested_terms,
    asr_vocabulary, corrected_segments, correct_recap, prompt_secrets, public_prompt_text, run_with_tools,
)
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageStat
from typing import Any
from collections.abc import Callable, Iterable

from streamclip.llm.prompts import (
    DEFAULT_EDITORIAL_PROFILE, DEFAULT_PUBLISH_TAGS, DEFAULT_PUBLISH_TID, EDITORIAL_PROFILES,
    HIGHLIGHT_EDITOR_SYSTEM, PUBLISH_PACKAGE_VERSION, STREAM_RECAP_SYSTEM, _EDITORIAL, editorial_prompt,
)

from streamclip.bilibili.uploader import (
    BilibiliUploader, SubmissionRejected, bilibili_visibility_flag, normalize_publish_visibility,
)

from streamclip.llm.client import LLMClient, LLMTransientError, normalize_llm_endpoint

from streamclip.bilibili.replay import (
    ReplayDownloader, _open_private_cookie_file, cookie_to_netscape, replay_source_id,
    validate_replay_url,
)


from streamclip.bilibili.danmaku import (
    DanmakuCollector, MAX_DANMAKU_XML_BYTES, _bili_packet, _bilibili_danmaku_events, _danmaku_jsonl,
    _is_xml_danmaku, _text_from_value, _wall_timestamp, convert_bilibili_danmaku, danmaku_stats,
    danmaku_window_signal, iter_bili_packets, load_danmaku_sidecar, normalize_danmaku_events,
    parse_danmaku_message,
)


from streamclip.asr.audio import (
    AudioTypeDetector, _EMOTION_ALIASES, _INA_RUNNER_SOURCE, _RICH_EMOTION_TAGS, _RICH_EVENT_ALIASES,
    _RICH_TAG_RE, _TIME_MS_KEYS, _TIME_SECOND_KEYS, _as_number, _audio_type_for_interval,
    _decode_pcm_mono, _emotion_from_mapping, _extract_time_range, _normalize_language, _normalize_speaker,
    _rich_tag_key, _time_to_seconds, _walk_json, build_cloud_non_speech_intervals, classify_audio_frame,
    extract_dashscope_content_metrics, infer_text_language, merge_audio_intervals,
    normalize_audio_intervals, normalize_audio_type, normalize_emotion, parse_rich_audio_text,
    parse_silencedetect_output, remap_trimmed_intervals, remap_trimmed_segments, summarize_speakers,
)

from streamclip.llm.editorial import (
    _clean_title_text, _danmaku_prompt_context, _highlight_overlap, _natural_clip_bounds,
    _normalize_tag_list, _pick, _segment_bounds, _speech_quote_key, _split_text, _transcript_piece_range,
    _transcript_text, analyze_transcript, build_markdown_recap, build_publish_description,
    build_publish_package, build_title_candidates, choose_representative_timestamp, clean_publish_title,
    curate_highlights, enrich_highlights_for_publish, event_completeness_score, extract_json,
    heuristic_highlights, is_legacy_heuristic_clip, normalize_clip_bounds, normalize_highlights,
    polish_highlight_copy, review_flags_for_candidate, score_event_completeness, select_highlights,
    select_publish_candidates, suggest_event_title, validate_editorial_highlights, visual_review_warning,
)

from streamclip.db.store import Database


from streamclip.bilibili.client import (
    BilibiliBackoff, BilibiliClient, BilibiliCooldown, _QrLoginNoRedirect, bilibili_login_uid,
    validate_bilibili_login_url,
)


from streamclip.asr.dashscope import (
    DashScopeTranscriber, Transcriber, _find_nested_string, _normalize_word_timestamps,
    _sentence_words_text, _stream_multipart_upload, build_dashscope_submit_body,
    configured_dashscope_languages, dashscope_language_hint_limit, dashscope_model_capabilities,
    dashscope_model_supports_diarization, dashscope_model_supports_rich_events, dashscope_request_mode,
    dashscope_supports_extended_parameters, dashscope_task_status, extract_dashscope_audio_events,
    find_dashscope_result_url, find_dashscope_task_id, is_dashscope_filetrans_model,
    is_qwen3_filetrans_model, is_qwen_audio_filetrans_model, normalize_dashscope_model,
    normalize_dashscope_segments, normalize_speaker_count, parse_dashscope_transcription,
    parse_language_hints,
)

from streamclip.media.ffmpeg import FFmpeg


from streamclip.media.subtitles import (
    _format_srt_timestamp, _split_subtitle_cues, asr_intermediate_suffixes, build_clip_srt,
    build_srt_from_segments, can_reuse_transcript, load_transcript_segments, load_verified_transcript,
    recording_transcript_path, wrap_subtitle_text,
)


from streamclip.pipeline.recorder import RecorderService
from streamclip.common import (
    APP_NAME, ASR_AUDIO_TIMELINE_VERSION, CLIP_RENDER_VERSION, CLIP_REVIEW_STATES,
    FILTER_PATH_ALIAS_RE, FONT_FILE_SUFFIXES, HARD_REVIEW_FLAGS, QWEN3_FILETRANS_MODEL,
    QWEN_AUDIO_FILETRANS_MODEL, QWEN_FILETRANS_MODEL, RENDER_SETTING_FIELDS, REVIEW_FLAG_LABELS,
    SENSEVOICE_MODEL, TaskCancelled, USER_AGENT, _brotli, _dpapi, _local_secret_key, _redact_secret,
    _sha256_file, asr_timeline_signature, ass_color, atomic_output, clip_render_signature,
    decrypt_cookie, encrypt_cookie, encrypt_secret, export_static_recap_bundle, ffmpeg_filter_path,
    font_family_name, format_seconds, format_task_id, normalize_font_name, normalize_hex_color,
    now_text, parse_cookie, parse_timecode, render_filename, runtime_root, safe_filename,
    split_cover_text, text_display_units, validate_cover, validate_range, write_json_atomic,
    write_text_atomic,
)


def run_self_test() -> None:
    """Smoke-test the shipped runtime using isolated disposable data."""
    import av
    if av.VideoFrame(16, 16, "yuv420p").to_image().size != (16, 16):
        raise RuntimeError("PyAV 视频帧转换不可用")
    with tempfile.TemporaryDirectory(prefix="streamclip-smoke-") as folder:
        settings = Settings(base_dir=folder)
        settings.ensure_dirs()
        db = Database(Path(folder) / "smoke.db")
        try:
            db.add_room("1", "离线自检")
            if db.get_room("1")["name"] != "离线自检" or normalize_publish_visibility("") != "self":
                raise RuntimeError("数据库或私密投稿默认值异常")
            with Image.open(Path(__file__).resolve().parents[1] / "assets/ui/app-icon-source.png") as icon:
                icon.verify()
        finally:
            db.close()
    print("StreamClip runtime smoke test passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--self-test", action="store_true", help="运行离线自检")
    parser.add_argument("--qml", action="store_true", help="兼容参数：当前默认使用 Qt Quick")
    parser.add_argument("--ui-self-test", action="store_true", help="运行 Qt Quick 离线界面与工作流自检")
    parser.add_argument("--song-self-test", metavar="MODEL_DIR", type=Path, help="用指定权重验证歌切推理与识曲组件")
    args = parser.parse_args()
    if args.self_test or args.ui_self_test or args.song_self_test:
        try:
            if args.self_test:
                run_self_test()
            elif args.song_self_test:
                from song_audio import SongAudioAnalyzer, WINDOW_BYTES
                from song_netease import NeteaseClient
                analyzer = SongAudioAnalyzer(args.song_self_test, "ffmpeg")
                analyzer.check_ready(verify=True)
                scores = analyzer.classify_pcm(bytes(WINDOW_BYTES))
                if not math.isfinite(scores.singing) or not NeteaseClient("ffmpeg").recognizer.is_file():
                    raise RuntimeError("歌切组件自检失败")
            else:
                from quick_ui_test import run
                run()
        except Exception:
            import traceback
            report = Path(tempfile.gettempdir()) / "liveclip-self-test-error.log"
            report.write_text(traceback.format_exc(), encoding="utf-8")
            raise SystemExit(1) from None
        return
    try:
        from quick_ui import run
        run()
    except Exception as exc:
        import traceback
        report = runtime_root() / "data" / "logs" / "startup-error.log"
        try:
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(traceback.format_exc(), encoding="utf-8")
            detail = f"启动失败：{exc}\n\n详细日志：{report}"
        except OSError:
            detail = f"启动失败：{exc}\n\n日志无法写入，请确认程序目录可写。"
        if getattr(sys, "frozen", False) and os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, detail, APP_NAME, 0x10)
        raise
