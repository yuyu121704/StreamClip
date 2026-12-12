"""DashScope transcription."""
from __future__ import annotations

import contextlib

import hashlib
import http.client
import http.cookiejar
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from streamclip.asr.audio import (
    AudioTypeDetector, _as_number, _audio_type_for_interval, _emotion_from_mapping, _extract_time_range,
    _normalize_language, _normalize_speaker, _walk_json, build_cloud_non_speech_intervals,
    extract_dashscope_content_metrics, infer_text_language, merge_audio_intervals, normalize_audio_type,
    parse_rich_audio_text, remap_trimmed_intervals, remap_trimmed_segments,
)
from streamclip.config import (
    DEFAULT_DASHSCOPE_ASR_URL, DEFAULT_DASHSCOPE_MODEL, DEFAULT_DASHSCOPE_TASKS_URL,
    DEFAULT_DASHSCOPE_UPLOADS_URL, LOCAL_ASR_MODEL, MOSS_ASR_MODEL, Settings,
)
from streamclip.media.ffmpeg import FFmpeg
from typing import Any
from collections.abc import Callable
from streamclip.common import (
    QWEN3_FILETRANS_MODEL, QWEN_AUDIO_FILETRANS_MODEL, SENSEVOICE_MODEL, USER_AGENT, _redact_secret,
    asr_timeline_signature, now_text,
)
from streamclip.llm.editorial import _pick


def normalize_dashscope_model(model: Any) -> str:
    """Normalize the model aliases accepted by the desktop settings UI."""
    value = str(model or "").strip().lower()
    if not value:
        return DEFAULT_DASHSCOPE_MODEL
    aliases = {
        "funasr": "fun-asr",
        "fun-asr-latest": "fun-asr",
        "fun-asr-multilingual": "fun-asr-mtl",
        "fun-asr-multi": "fun-asr-mtl",
        # Hikami-Go's ``qwen-asr`` alias refers to the Qwen3 file-transcribe
        # endpoint.  Do not collapse it into Qwen-Audio: their HTTP input
        # shapes and result paths are different.
        "qwen-asr": QWEN3_FILETRANS_MODEL,
        "qwen3-asr": QWEN3_FILETRANS_MODEL,
        # This desktop pipeline is asynchronous/long-audio, so a short-model
        # alias is promoted to its file-transcription counterpart.
        "qwen3-asr-flash": QWEN3_FILETRANS_MODEL,
        "qwen3-asr-flash-filetrans": QWEN3_FILETRANS_MODEL,
        "qwen-audio-3-asr": QWEN_AUDIO_FILETRANS_MODEL,
        "qwen-audio-3-asr-flash-filetrans": QWEN_AUDIO_FILETRANS_MODEL,
        "qwen-audio-3.0-asr-flash-filetrans": QWEN_AUDIO_FILETRANS_MODEL,
        "qwen-audio-3-asr-flash": QWEN_AUDIO_FILETRANS_MODEL,
        "qwen-audio-3.0-asr-flash": QWEN_AUDIO_FILETRANS_MODEL,
        "sensevoice": SENSEVOICE_MODEL,
        "sense-voice": SENSEVOICE_MODEL,
    }
    return aliases.get(value, value)


def is_qwen3_filetrans_model(model: Any) -> bool:
    normalized = str(normalize_dashscope_model(model)).strip().lower()
    return normalized == QWEN3_FILETRANS_MODEL or normalized.startswith(QWEN3_FILETRANS_MODEL + "-")


def is_qwen_audio_filetrans_model(model: Any) -> bool:
    normalized = str(normalize_dashscope_model(model)).strip().lower()
    return normalized == QWEN_AUDIO_FILETRANS_MODEL or normalized.startswith(QWEN_AUDIO_FILETRANS_MODEL + "-")


def is_dashscope_filetrans_model(model: Any) -> bool:
    # Only the existing 16 kHz, asynchronous pipeline is supported. New API
    # families need a request adapter before they can appear in this selector.
    return isinstance(model, str) and re.fullmatch(
        r"(?:fun-asr(?:-mtl)?|paraformer(?:-mtl)?-v[12]|sensevoice-v1|"
        r"qwen3-asr-flash-filetrans|qwen-audio-3\.0-asr-flash-filetrans)"
        r"(?:-\d{4}-\d{2}-\d{2})?", model,
    ) is not None


def dashscope_request_mode(model: Any) -> str:
    # Qwen3-ASR-Flash-Filetrans is the one asynchronous model whose HTTP
    # contract uses a singular ``file_url``.  Fun-ASR, Qwen-Audio and
    # Paraformer use the shared ``file_urls`` array contract.
    return "file_url" if is_qwen3_filetrans_model(model) else "file_urls"


def dashscope_supports_extended_parameters(model: Any) -> bool:
    """Whether the selected DashScope request accepts diarization/events.

    SenseVoice returns rich event/emotion tags in its transcript and does not
    expose Fun-ASR's speaker-diarization switches.  Fun-ASR, Paraformer and
    Qwen-Audio use the shared file-transcription parameters documented by
    DashScope.
    """
    normalized = normalize_dashscope_model(model)
    return is_qwen_audio_filetrans_model(normalized) or is_qwen3_filetrans_model(normalized) or normalized.startswith(("fun-asr", "paraformer"))


def dashscope_model_supports_diarization(model: Any) -> bool:
    normalized = normalize_dashscope_model(model)
    # Current DashScope docs expose diarization for Qwen-Audio, Fun-ASR and
    # Paraformer.  Qwen3 file-transcribe has language/emotion/word timestamps
    # but does not advertise diarization; omitting the flag avoids a 400 and
    # keeps the UI honest about which model provides speaker_id.
    return is_qwen_audio_filetrans_model(normalized) or normalized.startswith(("fun-asr", "paraformer"))


def dashscope_model_supports_rich_events(model: Any) -> bool:
    # SenseVoice emits event tags; Fun-ASR/Qwen are classified by the
    # optional inaSpeechSegmenter/energy pass instead.
    return normalize_dashscope_model(model) == SENSEVOICE_MODEL


def dashscope_model_capabilities(model: Any) -> dict[str, bool]:
    """Describe the cloud model features used by the clip pipeline."""
    normalized = normalize_dashscope_model(model)
    is_fun = normalized.startswith("fun-asr")
    is_paraformer = normalized.startswith("paraformer")
    is_qwen_audio = is_qwen_audio_filetrans_model(normalized)
    is_qwen3 = is_qwen3_filetrans_model(normalized)
    return {
        "multilingual": True,
        "speaker_diarization": dashscope_model_supports_diarization(normalized),
        # DashScope documents these as non-real-time ASR capabilities.  They
        # are model decisions (non-speech is omitted from the transcript),
        # not a separate ``audio_event_detection_enabled`` request flag.
        "singing_recognition": is_qwen_audio or is_qwen3 or is_fun or is_paraformer or normalized == SENSEVOICE_MODEL,
        "noise_rejection": is_qwen_audio or is_qwen3 or is_fun or is_paraformer or normalized == SENSEVOICE_MODEL,
        "content_duration": is_qwen_audio or is_qwen3 or is_fun or is_paraformer,
        "emotion": is_qwen3,
        "word_timestamps": is_qwen3,
    }


def dashscope_language_hint_limit(model: Any) -> int:
    """Return the service-side limit for language_hints.

    Leaving the field empty is the documented way to enable automatic
    language detection.  Fun-ASR accepts one optional hint, while Qwen-Audio
    accepts up to four; silently trimming here prevents an avoidable 400 and
    records the effective choice in the metadata.
    """
    normalized = normalize_dashscope_model(model)
    if is_qwen_audio_filetrans_model(normalized):
        return 4
    if normalized.startswith("fun-asr"):
        return 1
    if is_qwen3_filetrans_model(normalized):
        # Qwen3 file-transcribe accepts one ``language`` value rather than
        # the ``language_hints`` array used by Fun-ASR/Qwen-Audio.
        return 1
    return 4


def normalize_speaker_count(value: Any) -> int:
    """Normalize DashScope's optional speaker_count (0=automatic, 2..100)."""
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if count <= 0:
        return 0
    return min(100, max(2, count))


def configured_dashscope_languages(settings: Settings) -> list[str]:
    hints = parse_language_hints(settings.dashscope_language_hints)
    if not hints:
        hints = parse_language_hints(settings.dashscope_language)
    return hints


def parse_language_hints(value: Any) -> list[str]:
    """Parse the friendly comma/space separated language field.

    An empty value intentionally returns an empty list: DashScope then performs
    its own language detection instead of being forced into Chinese.
    """
    if isinstance(value, (list, tuple, set)):
        raw_values = [str(item) for item in value]
    else:
        raw_values = re.split(r"[,;\s、，；]+", str(value or ""))
    result: list[str] = []
    aliases = {
        "中文": "zh",
        "汉语": "zh",
        "普通话": "zh",
        "英语": "en",
        "英文": "en",
        "日语": "ja",
        "日文": "ja",
        "韩语": "ko",
        "韩文": "ko",
        "粤语": "yue",
        "越南语": "vi",
        "泰语": "th",
        "印尼语": "id",
        "法语": "fr",
        "德语": "de",
        "西班牙语": "es",
        "葡萄牙语": "pt",
        "俄语": "ru",
    }
    for item in raw_values:
        item = item.strip().lower()
        if not item or item in {"auto", "自动", "detect", "none"}:
            continue
        item = aliases.get(item, item)
        if re.fullmatch(r"[a-z]{2,8}(?:[-_][a-z0-9]{2,8})?", item) and item not in result:
            result.append(item.replace("_", "-"))
    return result[:16]


def build_dashscope_submit_body(settings: Settings, public_url: str, vocabulary: dict[str, int] | None = None) -> dict[str, Any]:
    """Build the current DashScope non-real-time transcription request."""
    model = normalize_dashscope_model(settings.dashscope_model)
    parameters: dict[str, Any] = {"channel_id": [0]}
    body: dict[str, Any] = {"model": model, "input": {}, "parameters": parameters}
    if dashscope_request_mode(model) == "file_url":
        # Qwen3-ASR-Flash-Filetrans deliberately differs from the other
        # asynchronous models: the input key is singular and language is a
        # singular ``language`` option.  It also exposes word timestamps.
        body["input"]["file_url"] = public_url
        hints = configured_dashscope_languages(settings)
        if hints:
            parameters["language"] = hints[0]
        parameters["enable_itn"] = False
        parameters["enable_words"] = True
    else:
        # Fun-ASR and Qwen-Audio require an array, even for one file.  This
        # also works with the temporary ``oss://`` URL returned by DashScope.
        body["input"]["file_urls"] = [public_url]
        hints = configured_dashscope_languages(settings)
        if hints:
            parameters["language_hints"] = hints[: dashscope_language_hint_limit(model)]

    if dashscope_model_supports_diarization(model) and bool(settings.dashscope_diarization_enabled):
        parameters["diarization_enabled"] = True
        speaker_count = normalize_speaker_count(settings.dashscope_speaker_count)
        if speaker_count:
            parameters["speaker_count"] = speaker_count

    # ``vocabulary_id`` belongs inside parameters in the current HTTP
    # contract.  SenseVoice has its own rich-event tags and does not accept
    # Fun-ASR/Qwen controls, so leave it untouched.
    if model == "fun-asr" and vocabulary:
        parameters["vocabulary"] = vocabulary
    vocabulary_id = str(settings.dashscope_vocabulary_id or "").strip()
    if vocabulary_id and dashscope_supports_extended_parameters(model) and not is_qwen3_filetrans_model(model):
        parameters["vocabulary_id"] = vocabulary_id
    return body


def _find_nested_string(raw: Any, keys: tuple[str, ...]) -> str:
    for value in _walk_json(raw):
        if isinstance(value, dict):
            for key in keys:
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
    return ""


def find_dashscope_task_id(raw: Any) -> str:
    for value in _walk_json(raw):
        if isinstance(value, dict):
            for key in ("task_id", "taskId"):
                candidate = value.get(key)
                if candidate not in (None, "") and not isinstance(candidate, (dict, list)):
                    return str(candidate).strip()
    return ""


def dashscope_task_status(raw: Any) -> str:
    value = _find_nested_string(raw, ("task_status", "taskStatus"))
    if not value:
        value = _find_nested_string(raw, ("status",))
    return value.upper().strip()


def find_dashscope_result_url(raw: Any) -> str:
    # Prefer transcription_url/result_url over generic URLs in metadata.
    value = _find_nested_string(raw, ("transcription_url", "transcriptionUrl", "result_url", "resultUrl"))
    if value:
        return value
    for obj in _walk_json(raw):
        if isinstance(obj, dict):
            candidate = obj.get("url")
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                return candidate
    return ""


def extract_dashscope_audio_events(raw: Any, duration: float | None = None) -> list[dict[str, Any]]:
    """Read optional audio-event intervals returned by Fun-ASR.

    The service has used both ``audio_events`` and ``events`` in result
    payloads; only entries with a recognizable time range are retained.
    """
    result: list[dict[str, Any]] = []
    for obj in _walk_json(raw):
        if not isinstance(obj, dict):
            continue
        for key in ("audio_events", "audioEvents", "audio_event", "audioEvent", "events"):
            items = obj.get(key)
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                time_range = _extract_time_range(item, duration, prefer_milliseconds=True)
                if time_range is None:
                    continue
                start, end = time_range
                label = normalize_audio_type(_pick(item, "audio_type", "event_type", "event", "label", "type", "name"))
                if end <= start or label == "unknown":
                    continue
                confidence = _as_number(_pick(item, "confidence", "score", "probability", default=0.0)) or 0.0
                result.append({"start": round(max(0.0, start), 3), "end": round(max(0.0, end), 3), "audio_type": label, "confidence": round(max(0.0, min(1.0, confidence)), 3)})
        # SenseVoice encodes events as rich tags inside sentence text rather
        # than returning a separate ``audio_events`` array.  Attach the whole
        # sentence interval to each event; this is deliberately conservative
        # and keeps the original timeline intact for clipping.
        sentences = obj.get("sentences")
        if isinstance(sentences, list):
            for sentence in sentences:
                if not isinstance(sentence, dict):
                    continue
                raw_text = _pick(sentence, "text", "content", "transcript", default="")
                _cleaned, rich_type, rich_events, _emotions = parse_rich_audio_text(raw_text)
                if not rich_events:
                    continue
                time_range = _extract_time_range(sentence, duration)
                if time_range is None:
                    continue
                start, end = time_range
                if duration:
                    start = min(max(0.0, start), max(0.0, float(duration)))
                    end = min(max(start, end), max(0.0, float(duration)))
                if end <= start:
                    continue
                for event in rich_events:
                    label = normalize_audio_type(event)
                    if label == "unknown":
                        continue
                    result.append({
                        "start": round(max(0.0, start), 3),
                        "end": round(max(0.0, end), 3),
                        "audio_type": label,
                        "event": event,
                        "confidence": 1.0,
                    })
    return merge_audio_intervals(result)


def _sentence_words_text(words: Any) -> str:
    if not isinstance(words, list):
        return ""
    values: list[str] = []
    for word in words:
        if isinstance(word, dict):
            text = str(_pick(word, "text", "word", "token", default="") or "")
            if text.strip():
                punctuation = str(_pick(word, "punctuation", "punct", default="") or "")
                values.append(text + punctuation)
    return "".join(values)


def _normalize_word_timestamps(words: Any, duration: float | None = None) -> list[dict[str, Any]]:
    """Keep Qwen3 word-level timestamps in the same seconds timeline as clips."""
    if not isinstance(words, list):
        return []
    normalized: list[dict[str, Any]] = []
    for word in words:
        if not isinstance(word, dict):
            continue
        text = str(_pick(word, "text", "word", "token", default="") or "")
        punctuation = str(_pick(word, "punctuation", "punct", default="") or "")
        if not text and not punctuation:
            continue
        time_range = _extract_time_range(word, duration)
        if time_range is None:
            # A malformed word must not make the whole sentence disappear.
            # Keep the text only when the service omitted word timestamps.
            if text or punctuation:
                item: dict[str, Any] = {"text": text, "punctuation": punctuation}
                if punctuation and not text:
                    item["text"] = punctuation
                normalized.append(item)
            continue
        start, end = time_range
        if duration:
            start = min(max(0.0, start), float(duration))
            end = min(max(start, end), float(duration))
        if end <= start:
            continue
        item = {
            "start": round(max(0.0, start), 3),
            "end": round(max(0.0, end), 3),
            "text": text,
        }
        if punctuation:
            item["punctuation"] = punctuation
        normalized.append(item)
    return normalized


def parse_dashscope_transcription(
    raw: Any,
    duration: float | None = None,
    audio_types: list[dict[str, Any]] | None = None,
    *,
    include_rich_events: bool = True,
) -> list[dict[str, Any]]:
    """Flatten DashScope transcripts[].sentences[] into the app timeline.

    DashScope has returned a few equivalent nesting variants over time; this
    parser accepts all of them and keeps speaker/channel/language metadata.
    """
    duration_value = max(0.0, float(duration or 0.0))
    result: list[dict[str, Any]] = []
    fingerprints: set[tuple[float, float, str, str, str]] = set()
    sentence_containers: list[tuple[dict[str, Any], list[Any]]] = []
    for obj in _walk_json(raw):
        if not isinstance(obj, dict):
            continue
        sentences = obj.get("sentences")
        if isinstance(sentences, list):
            sentence_containers.append((obj, sentences))
    for container, sentences in sentence_containers:
        channel = _pick(container, "channel_id", "channelId", default=0)
        language = _normalize_language(_pick(container, "language", "lang", "language_code", "lang_code", default=""))
        container_speaker = _normalize_speaker(_pick(container, "speaker_id", "speakerId", "speaker", "spk_id", default=""))
        for sentence in sentences:
            if not isinstance(sentence, dict):
                continue
            raw_text = str(_pick(sentence, "text", "content", "transcript", default="") or "").strip()
            text, rich_audio_type, rich_events, rich_emotions = parse_rich_audio_text(raw_text)
            word_timestamps = _normalize_word_timestamps(sentence.get("words"), duration_value or None)
            if not include_rich_events:
                rich_audio_type, rich_events, rich_emotions = "unknown", [], []
            if not text:
                text = _sentence_words_text(sentence.get("words")).strip()
            if not text and not rich_events:
                continue
            time_range = _extract_time_range(sentence, duration_value or None)
            if time_range is None:
                continue
            start, end = time_range
            if end <= start:
                end = start + 0.1
            if duration_value:
                start = min(duration_value, max(0.0, start))
                end = min(duration_value, max(start, end))
            if end <= start:
                continue
            sentence_language = _normalize_language(_pick(sentence, "language", "lang", "language_code", "lang_code", "locale", default=language) or language)
            language_source = "dashscope" if sentence_language else ""
            if not sentence_language:
                sentence_language = infer_text_language(text)
                language_source = "text_inference" if sentence_language else ""
            speaker = _normalize_speaker(_pick(sentence, "speaker_id", "speakerId", "speaker", "spk_id", default=container_speaker))
            channel_value = _normalize_speaker(_pick(sentence, "channel_id", "channelId", default=channel))
            audio_type = normalize_audio_type(_pick(sentence, "audio_type", "audioType", "audio_event", "event_type", "event", "label", "type", default=""))
            confidence = _as_number(_pick(sentence, "confidence", "score", default=0)) or 0.0
            sentence_emotion = _emotion_from_mapping(sentence)
            if audio_type == "unknown" and rich_audio_type != "unknown":
                audio_type = rich_audio_type
                confidence = max(confidence, 1.0)
            if audio_type == "unknown" and audio_types:
                audio_type, overlap_confidence = _audio_type_for_interval(audio_types, start, end)
                confidence = max(confidence, overlap_confidence)
            # A sentence returned by ASR is speech unless an overlapping
            # classifier/event interval explicitly says otherwise.  Keeping
            # this default makes downstream filtering deterministic when an
            # endpoint omits audio-event metadata.
            if audio_type == "unknown":
                audio_type = "speech"
            key = (round(start, 2), round(end, 2), text, str(speaker), str(channel_value))
            if key in fingerprints:
                continue
            fingerprints.add(key)
            normalized_segment = {
                "start": round(start, 2),
                "end": round(end, 2),
                "text": text,
                "speaker_id": speaker,
                "channel_id": channel_value if channel_value != "" else 0,
                "language": sentence_language,
                "audio_type": audio_type,
                "audio_type_confidence": round(min(1.0, max(0.0, confidence)), 3),
            }
            if language_source:
                normalized_segment["language_source"] = language_source
            sentence_id = _pick(sentence, "sentence_id", "sentenceId")
            if sentence_id not in (None, ""):
                normalized_segment["sentence_id"] = sentence_id
            if word_timestamps:
                normalized_segment["words"] = word_timestamps
            if rich_events:
                normalized_segment["audio_events"] = rich_events
            emotions = list(dict.fromkeys([*rich_emotions, sentence_emotion] if sentence_emotion else rich_emotions))
            if emotions:
                normalized_segment["emotions"] = emotions
                normalized_segment["emotion"] = emotions[0]
            result.append(normalized_segment)

    # Some compatible endpoints expose generic segments rather than transcripts.
    if not result:
        for obj in _walk_json(raw):
            if not isinstance(obj, dict) or not isinstance(obj.get("segments"), list):
                continue
            for segment in obj["segments"]:
                if not isinstance(segment, dict):
                    continue
                raw_text = str(_pick(segment, "text", "content", "transcript", default="") or "").strip()
                text, rich_audio_type, rich_events, rich_emotions = parse_rich_audio_text(raw_text)
                word_timestamps = _normalize_word_timestamps(segment.get("words"), duration_value or None)
                if not include_rich_events:
                    rich_audio_type, rich_events, rich_emotions = "unknown", [], []
                if not text:
                    text = _sentence_words_text(segment.get("words")).strip()
                if not text and not rich_events:
                    continue
                time_range = _extract_time_range(segment, duration_value or None)
                if time_range is None:
                    continue
                start, end = time_range
                if duration_value:
                    start, end = min(duration_value, max(0.0, start)), min(duration_value, max(0.0, end))
                if end <= start:
                    continue
                audio_type = normalize_audio_type(_pick(segment, "audio_type", "audioType", "audio_event", "event_type", "event", "label", "type", default=""))
                confidence = _as_number(segment.get("confidence")) or 0.0
                segment_emotion = _emotion_from_mapping(segment)
                if audio_type == "unknown" and rich_audio_type != "unknown":
                    audio_type = rich_audio_type
                    confidence = max(confidence, 1.0)
                if audio_type == "unknown" and audio_types:
                    audio_type, confidence = _audio_type_for_interval(audio_types, start, end)
                if audio_type == "unknown":
                    audio_type = "speech"
                language = _normalize_language(_pick(segment, "language", "lang", "language_code", "lang_code", "locale", default=""))
                language_source = "dashscope" if language else ""
                if not language:
                    language = infer_text_language(text)
                    language_source = "text_inference" if language else ""
                normalized_segment = {
                    "start": round(start, 2),
                    "end": round(end, 2),
                    "text": text,
                    "speaker_id": _normalize_speaker(_pick(segment, "speaker_id", "speaker", default="")),
                    "channel_id": _pick(segment, "channel_id", "channel", default=0),
                    "language": language,
                    "audio_type": audio_type,
                    "audio_type_confidence": round(min(1.0, max(0.0, confidence)), 3),
                }
                if language_source:
                    normalized_segment["language_source"] = language_source
                sentence_id = _pick(segment, "sentence_id", "sentenceId")
                if sentence_id not in (None, ""):
                    normalized_segment["sentence_id"] = sentence_id
                if word_timestamps:
                    normalized_segment["words"] = word_timestamps
                if rich_events:
                    normalized_segment["audio_events"] = rich_events
                emotions = list(dict.fromkeys([*rich_emotions, segment_emotion] if segment_emotion else rich_emotions))
                if emotions:
                    normalized_segment["emotions"] = emotions
                    normalized_segment["emotion"] = emotions[0]
                result.append(normalized_segment)
            if result:
                break
    if not result:
        text = _find_nested_string(raw, ("text", "transcription", "content"))
        if text:
            text, rich_audio_type, rich_events, rich_emotions = parse_rich_audio_text(text)
            if not include_rich_events:
                rich_audio_type, rich_events, rich_emotions = "unknown", [], []
            inferred_language = infer_text_language(text)
            result = [{
                "start": 0.0,
                "end": round(duration_value, 2),
                "text": text,
                "speaker_id": "",
                "channel_id": 0,
                "language": inferred_language,
                "audio_type": rich_audio_type if rich_audio_type != "unknown" else "speech",
                "audio_type_confidence": 1.0 if rich_audio_type != "unknown" else 0.0,
            }]
            if inferred_language:
                result[0]["language_source"] = "text_inference"
            if rich_events:
                result[0]["audio_events"] = rich_events
            if rich_emotions:
                result[0]["emotions"] = rich_emotions
    result.sort(key=lambda item: (float(item.get("start") or 0.0), float(item.get("end") or 0.0)))
    return result


# Friendly aliases used by offline checks and future integrations.
normalize_dashscope_segments = parse_dashscope_transcription


def _stream_multipart_upload(url: str, fields: dict[str, str], file_path: Path, timeout: int, secret: str = "") -> None:
    """Stream the temporary OSS upload without loading a long recording in RAM."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("DashScope 返回了无效的临时上传地址")
    try:
        file_info = file_path.stat()
    except OSError as exc:
        raise RuntimeError(f"无法读取待上传的 ASR 音频：{exc}") from exc
    if not file_path.is_file():
        raise RuntimeError("待上传的 ASR 音频不是普通文件")
    boundary = "----LiveClipDashScope" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    content_type = "audio/wav" if file_path.suffix.lower() == ".wav" else "audio/mpeg"
    file_header = f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{file_path.name}\"\r\nContent-Type: {content_type}\r\n\r\n".encode()
    prefix = b"".join(chunks) + file_header
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
    file_size = file_info.st_size
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    connection: http.client.HTTPConnection
    if parsed.scheme == "https":
        connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=timeout)
    else:
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        connection.putrequest("POST", target)
        connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        connection.putheader("Content-Length", str(len(prefix) + file_size + len(suffix)))
        connection.putheader("Connection", "close")
        connection.putheader("User-Agent", USER_AGENT)
        connection.endheaders()
        connection.send(prefix)
        with file_path.open("rb") as source:
            while True:
                data = source.read(1024 * 1024)
                if not data:
                    break
                connection.send(data)
        connection.send(suffix)
        response = connection.getresponse()
        response_body = response.read(4096).decode("utf-8", errors="replace")
        if response.status < 200 or response.status >= 300:
            raise RuntimeError(f"DashScope 临时音频上传失败 HTTP {response.status}: {_redact_secret(response_body, secret)}")
    except OSError as exc:
        raise RuntimeError(f"DashScope 临时音频上传网络失败：{_redact_secret(exc, secret)}") from exc
    finally:
        connection.close()


class DashScopeTranscriber:
    """Cloud ASR client: temporary OSS upload -> async task -> result JSON."""

    def __init__(self, settings: Settings, opener: Callable[..., Any] | None = None, uploader: Callable[..., Any] | None = None, ffmpeg: FFmpeg | None = None):
        self.settings = settings
        self.opener = opener or self._open_request
        self.uploader = uploader or _stream_multipart_upload
        self.ffmpeg = ffmpeg
        self.detector = AudioTypeDetector(settings, ffmpeg)
        self.last_audio_types: list[dict[str, Any]] = []
        self.last_cloud_metrics: dict[str, Any] = {}
        self.last_metadata: dict[str, Any] = {}

    @staticmethod
    def _open_request(request: urllib.request.Request, timeout: int) -> Any:
        # The system proxy reproducibly breaks TLS to domestic Aliyun endpoints.
        # Domain-scoped direct routing keeps normal TLS verification and leaves
        # custom gateways on the user's configured proxy path.
        host = urllib.parse.urlsplit(request.full_url).hostname or ""
        if host == "aliyuncs.com" or host.endswith(".aliyuncs.com"):
            return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout)

    def _api_key(self) -> str:
        direct = str(self.settings.dashscope_api_key or "").strip()
        if direct:
            return direct
        env_name = str(self.settings.dashscope_api_key_env or "DASHSCOPE_API_KEY").strip() or "DASHSCOPE_API_KEY"
        return os.environ.get(env_name, "").strip()

    def list_models(self) -> list[str]:
        api_key = self._api_key()
        if not api_key:
            raise ValueError("请填写阿里云 ASR Key，或配置 DASHSCOPE_API_KEY 环境变量。")
        if any(char.isspace() or ord(char) < 32 for char in api_key):
            raise ValueError("阿里云 ASR Key 不能包含空白或控制字符。")
        endpoint = str(self.settings.dashscope_asr_url or DEFAULT_DASHSCOPE_ASR_URL).strip()
        parsed = urllib.parse.urlsplit(endpoint)
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or "/api/v1/" not in parsed.path
                or any(char.isspace() or ord(char) < 32 for char in endpoint)):
            raise ValueError("ASR API 地址无效，应使用包含 /api/v1/ 的 DashScope 接口地址。")
        path = parsed.path.split("/api/v1/", 1)[0] + "/api/v1/models"
        models, received = set(), 0
        # Bound a malformed catalog at 20 pages; never silently return a partial list.
        for page in range(1, 21):
            query = urllib.parse.urlencode({"capabilities": "ASR", "page_no": page, "page_size": 100})
            url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))
            request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
            request.add_unredirected_header("Authorization", f"Bearer {api_key}")
            try:
                with self.opener(request, timeout=20) as response:
                    if response.geturl() != url:
                        raise RuntimeError("ASR 模型接口发生重定向，请检查 DashScope API 地址。")
                    raw = response.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise RuntimeError("ASR 模型列表响应过大，请检查接口地址。")
                data = json.loads(raw.decode("utf-8-sig"))
            except urllib.error.HTTPError as exc:
                status = exc.code
                exc.close()
                detail = "请检查 ASR Key 及权限" if status in {401, 403} else "请检查接口或稍后重试"
                raise RuntimeError(f"获取 ASR 模型失败（HTTP {status}），{detail}。") from exc
            except (TimeoutError, urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                raise RuntimeError("连接 ASR 模型接口失败或超时，请检查网络后重试。") from exc
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise RuntimeError("ASR 接口没有返回有效的模型列表。") from exc
            output = data.get("output") if isinstance(data, dict) and data.get("success") is True else None
            items = output.get("models") if isinstance(output, dict) else None
            total = output.get("total") if isinstance(output, dict) else None
            if (not isinstance(items, list) or type(total) is not int or total < 0
                    or output.get("page_no") != page):
                raise RuntimeError("ASR 模型列表格式不正确，请检查接口地址。")
            for item in items:
                if isinstance(item, dict) and is_dashscope_filetrans_model(item.get("model")):
                    models.add(item["model"])
            received += len(items)
            if received >= total:
                break
            if not items:
                raise RuntimeError("ASR 模型列表分页不完整，请重新加载。")
        else:
            raise RuntimeError("ASR 模型列表页数过多，请检查接口地址。")
        if not models:
            raise RuntimeError("接口未返回兼容录音文件转写的 ASR 模型。")
        return sorted(models, key=lambda model: (model != DEFAULT_DASHSCOPE_MODEL, model))

    def _json_request(self, url: str, method: str = "GET", payload: Any = None, headers: dict[str, str] | None = None, timeout: int | None = None) -> Any:
        api_key = self._api_key()
        if not api_key:
            raise RuntimeError("未配置 DashScope API Key（可在设置中填写，或设置 DASHSCOPE_API_KEY 环境变量）")
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Authorization": f"Bearer {api_key}"}
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)
        attempts = max(0, int(self.settings.dashscope_retry_count or 0))
        request_timeout = int(timeout or min(max(60, int(self.settings.dashscope_timeout)), 900))
        last_error: Exception | None = None
        for attempt in range(attempts + 1):
            request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
            retryable = False
            try:
                with self.opener(request, timeout=request_timeout) as response:
                    raw_body = response.read()
                if not raw_body:
                    return {}
                return json.loads(raw_body.decode("utf-8-sig"))
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:1200]
                except Exception:
                    detail = ""
                last_error = RuntimeError(f"DashScope 请求失败 HTTP {exc.code}: {_redact_secret(detail, api_key)}")
                retryable = exc.code == 429 or exc.code >= 500
            except urllib.error.URLError as exc:
                last_error = RuntimeError(f"DashScope 网络请求失败：{_redact_secret(exc.reason, api_key)}")
                retryable = True
            except (TimeoutError, OSError) as exc:
                last_error = RuntimeError(f"DashScope 网络请求失败：{_redact_secret(exc, api_key)}")
                retryable = True
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise RuntimeError(f"DashScope 返回格式异常：{_redact_secret(exc, api_key)}") from exc
            if attempt >= attempts or not retryable:
                break
            delay = min(30.0, float(2**attempt))
            time.sleep(delay)
        raise last_error or RuntimeError("DashScope 请求失败")

    def _upload_audio(self, audio_path: Path, progress: Callable[[str], None]) -> str:
        uploads_url = str(self.settings.dashscope_uploads_url or DEFAULT_DASHSCOPE_UPLOADS_URL).strip() or DEFAULT_DASHSCOPE_UPLOADS_URL
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(uploads_url).query, keep_blank_values=True)
        query["action"] = ["getPolicy"]
        query["model"] = [normalize_dashscope_model(self.settings.dashscope_model)]
        parsed = urllib.parse.urlsplit(uploads_url)
        policy_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query, doseq=True), parsed.fragment))
        progress("向 DashScope 申请临时音频上传地址…")
        policy_response = self._json_request(policy_url, timeout=120)
        policy = policy_response.get("data") if isinstance(policy_response, dict) else None
        if not isinstance(policy, dict):
            policy = policy_response if isinstance(policy_response, dict) else {}
        upload_host = str(policy.get("upload_host") or policy.get("uploadHost") or "").strip()
        required = {"policy": policy.get("policy"), "signature": policy.get("signature"), "upload_dir": policy.get("upload_dir"), "oss_access_key_id": policy.get("oss_access_key_id") or policy.get("access_key_id")}
        if not upload_host or any(value in (None, "") for value in required.values()):
            # A few gateway versions wrap the policy below ``output`` or use
            # camelCase names.  Find the first object that has the complete
            # contract instead of failing with an unhelpful KeyError.
            for candidate in _walk_json(policy_response):
                if not isinstance(candidate, dict):
                    continue
                candidate_host = str(candidate.get("upload_host") or candidate.get("uploadHost") or "").strip()
                candidate_required = {
                    "policy": candidate.get("policy"),
                    "signature": candidate.get("signature") or candidate.get("Signature"),
                    "upload_dir": candidate.get("upload_dir") or candidate.get("uploadDir"),
                    "oss_access_key_id": candidate.get("oss_access_key_id") or candidate.get("access_key_id") or candidate.get("ossAccessKeyId"),
                }
                if candidate_host and all(value not in (None, "") for value in candidate_required.values()):
                    policy = candidate
                    upload_host, required = candidate_host, candidate_required
                    break
        if not upload_host or any(value in (None, "") for value in required.values()):
            code = policy_response.get("code") if isinstance(policy_response, dict) else ""
            message = policy_response.get("message") if isinstance(policy_response, dict) else ""
            raise RuntimeError(f"DashScope 临时上传策略不完整（code={code or ''}，message={_redact_secret(message, self._api_key())}）")
        max_mb = _as_number(policy.get("max_file_size_mb"))
        if max_mb is not None and max_mb > 0 and audio_path.stat().st_size > max_mb * 1024 * 1024:
            raise RuntimeError(f"ASR 音频超过 DashScope 上传限制（{max_mb:.0f} MB）")
        object_key = str(required["upload_dir"]).rstrip("/") + "/" + audio_path.name
        fields = {
            "OSSAccessKeyId": str(required["oss_access_key_id"]),
            "policy": str(required["policy"]),
            "Signature": str(required["signature"]),
            "key": object_key,
            "x-oss-object-acl": str(policy.get("x_oss_object_acl") or policy.get("x-oss-object-acl") or "private"),
            "x-oss-forbid-overwrite": str(policy.get("x_oss_forbid_overwrite") or policy.get("x-oss-forbid-overwrite") or "true"),
            "success_action_status": "200",
        }
        progress("上传 ASR 音频到 DashScope 临时存储…")
        self.uploader(upload_host, fields, audio_path, min(max(60, int(self.settings.dashscope_timeout)), 1800), self._api_key())
        # OSS resources returned by this endpoint are accepted by DashScope
        # when X-DashScope-OssResourceResolve=enable is sent on submit.
        return "oss://" + object_key.lstrip("/")

    def _submit(self, public_url: str, progress: Callable[[str], None], vocabulary: dict[str, int] | None = None) -> tuple[str, Any]:
        body = build_dashscope_submit_body(self.settings, public_url, vocabulary)
        headers = {"X-DashScope-Async": "enable"}
        if public_url.lower().startswith("oss://"):
            headers["X-DashScope-OssResourceResolve"] = "enable"
        endpoint = str(self.settings.dashscope_asr_url or DEFAULT_DASHSCOPE_ASR_URL).strip() or DEFAULT_DASHSCOPE_ASR_URL
        progress(f"提交 DashScope ASR 任务（{normalize_dashscope_model(self.settings.dashscope_model)}）…")
        response = self._json_request(endpoint, method="POST", payload=body, headers=headers, timeout=180)
        task_id = find_dashscope_task_id(response)
        if not task_id:
            if dashscope_task_status(response) in {"SUCCEEDED", "SUCCESS", "COMPLETED"}:
                return "", response
            raise RuntimeError("DashScope 提交响应中没有 task_id")
        return task_id, response

    def _poll(self, task_id: str, progress: Callable[[str], None]) -> Any:
        endpoint = (str(self.settings.dashscope_tasks_url or DEFAULT_DASHSCOPE_TASKS_URL).strip() or DEFAULT_DASHSCOPE_TASKS_URL).rstrip("/") + "/" + urllib.parse.quote(task_id, safe="")
        deadline = time.monotonic() + max(60, int(self.settings.dashscope_timeout))
        interval = max(0, int(self.settings.dashscope_poll_interval))
        last_status = ""
        while time.monotonic() < deadline:
            response = self._json_request(endpoint, timeout=180)
            status = dashscope_task_status(response)
            if status and status != last_status:
                progress(f"DashScope ASR 任务状态：{status}")
                last_status = status
            if status in {"SUCCEEDED", "SUCCESS", "COMPLETED"}:
                return response
            if status in {"FAILED", "CANCELED", "CANCELLED", "ERROR", "UNKNOWN"}:
                detail = _find_nested_string(response, ("message", "error_message", "error"))
                raise RuntimeError(f"DashScope ASR 任务失败（{status}）：{_redact_secret(detail, self._api_key())}")
            if interval:
                time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        raise RuntimeError("DashScope ASR 任务轮询超时，请稍后重试该录播")

    def _fetch_result(self, url: str) -> Any:
        # Result URLs are signed temporary links and do not need the API key;
        # omitting Authorization also avoids leaking the key to OSS/CDN hosts.
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, method="GET")
        try:
            with self.opener(request, timeout=min(max(60, int(self.settings.dashscope_timeout)), 900)) as response:
                payload = response.read()
            return json.loads(payload.decode("utf-8-sig"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:800]
            raise RuntimeError(f"下载 DashScope 转写结果失败 HTTP {exc.code}: {_redact_secret(detail)}") from exc
        except (urllib.error.URLError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"下载 DashScope 转写结果失败：{_redact_secret(exc)}") from exc

    @staticmethod
    def _task_checkpoint_path(audio_path: Path) -> Path:
        return audio_path.with_suffix(audio_path.suffix + ".dashscope-task.json")

    def _save_task_checkpoint(self, audio_path: Path, task_id: str, timeline: list[dict[str, float]]) -> None:
        """Persist only resumable task metadata; never persist credentials."""
        from app import write_json_atomic
        if not task_id:
            return
        try:
            info = audio_path.stat()
            payload = {
                "task_id": task_id,
                "model": normalize_dashscope_model(self.settings.dashscope_model),
                "audio_path": str(audio_path.resolve()),
                "audio_size": info.st_size,
                "audio_mtime_ns": info.st_mtime_ns,
                "timeline": timeline,
                "created_at": now_text(),
            }
            checkpoint = self._task_checkpoint_path(audio_path)
            write_json_atomic(checkpoint, payload)
        except (OSError, TypeError, ValueError) as exc:
            # A read-only data directory must not make a paid ASR task fail.
            logging.getLogger(__name__).warning("无法保存 DashScope 任务断点：%s", _redact_secret(exc))

    def _load_task_checkpoint(self, audio_path: Path) -> dict[str, Any] | None:
        checkpoint = self._task_checkpoint_path(audio_path)
        try:
            raw = json.loads(checkpoint.read_text(encoding="utf-8"))
            info = audio_path.stat()
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        task_id = str(raw.get("task_id") or "").strip()
        if not task_id or normalize_dashscope_model(raw.get("model")) != normalize_dashscope_model(self.settings.dashscope_model):
            return None
        try:
            if int(raw.get("audio_size")) != info.st_size or int(raw.get("audio_mtime_ns")) != info.st_mtime_ns:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        timeline = raw.get("timeline")
        if not isinstance(timeline, list):
            timeline = []
        return {"task_id": task_id, "timeline": timeline}

    def _clear_task_checkpoint(self, audio_path: Path) -> None:
        with contextlib.suppress(OSError):
            self._task_checkpoint_path(audio_path).unlink(missing_ok=True)

    def transcribe(self, audio_path: Path, progress: Callable[[str], None], duration: float | None = None, vocabulary: dict[str, int] | None = None) -> list[dict[str, Any]]:
        progress = progress or (lambda _message: None)
        if audio_path.suffix.lower() == ".wav" or duration is None or duration > 7200:
            try:
                with wave.open(str(audio_path), "rb") as wav:
                    duration = wav.getnframes() / wav.getframerate()
            except (OSError, wave.Error, EOFError):
                pass
        if duration and duration > 7200:
            prior = (audio_path, audio_path.with_suffix(".upload.mp3"), audio_path.with_suffix(".speech.wav"), audio_path.with_suffix(".speech.upload.mp3"))
            if not self.settings.dashscope_temporary_upload:
                progress("自有公开 URL 对应整份音频，使用该地址提交单项 ASR 任务。启用临时上传可自动分段。")
            elif any(self._load_task_checkpoint(path) for path in prior):
                progress("恢复升级前已提交的整场 ASR 任务…")
            else:
                return self._transcribe_chunks(audio_path, progress, vocabulary)
        return self._transcribe_one(audio_path, progress, duration, vocabulary)

    def _transcribe_chunks(self, source: Path, progress: Callable[[str], None], vocabulary: dict[str, int] | None) -> list[dict[str, Any]]:
        from app import write_json_atomic
        with wave.open(str(source), "rb") as wav:
            rate, frames = wav.getframerate(), wav.getnframes()
            if wav.getsampwidth() != 2 or wav.getnchannels() != 1:
                raise ValueError("长录播 ASR 需要先提取 16 位单声道 PCM 音频")
            duration = frames / rate
            edges = [0]
            limit = int(32768 * 10 ** (self.settings.vad_noise_db / 20))
            while frames - max(0, edges[-1] - rate) > 7200 * rate:
                # Reserve a second either side for overlap. A one-second quiet
                # window near the limit avoids decoding the entire file for VAD.
                target = edges[-1] + 7198 * rate
                boundary = target
                for distance in range(30):
                    wav.setpos(target - (distance + 1) * rate)
                    samples = memoryview(wav.readframes(rate)).cast("h")
                    if max(samples) <= limit and min(samples) >= -limit:
                        boundary = target - distance * rate - rate // 2
                        break
                edges.append(boundary)
            edges.append(frames)
        bounds = [(max(0, a - rate), min(frames, b + rate)) for a, b in zip(edges, edges[1:], strict=False)]
        signature_data = [1, asr_timeline_signature(source), edges, build_dashscope_submit_body(self.settings, "", vocabulary),
                          self.settings.dashscope_asr_url, self.settings.dashscope_tasks_url, self.settings.audio_type_detection,
                          self.settings.audio_type_detector, self.settings.audio_type_filter_asr, self.settings.audio_type_min_segment,
                          self.settings.ina_script, self.settings.ina_python, self.settings.dashscope_audio_event_detection_enabled]
        signature = hashlib.sha256(json.dumps(signature_data, sort_keys=True).encode()).hexdigest()
        state_path = source.with_suffix(source.suffix + ".chunks.json")
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        if not isinstance(state, dict) or state.get("signature") != signature or not isinstance(state.get("jobs"), dict):
            state = {"signature": signature, "jobs": {}}
        lock = threading.Lock()
        def run_chunk(index: int) -> tuple[list, dict]:
            key = str(index + 1)
            with lock:
                saved = state["jobs"].get(key, {})
            if isinstance(saved, dict) and isinstance(saved.get("segments"), list) and isinstance(saved.get("metadata"), dict):
                progress(f"复用已完成的 ASR 分段 {key}/{len(bounds)}")
                return saved["segments"], saved["metadata"]
            def save(value):
                with lock:
                    state["jobs"][key] = value or {}
                    write_json_atomic(state_path, state)
            start, end = bounds[index]
            with tempfile.TemporaryDirectory(prefix="streamclip-asr-") as folder:
                path = Path(folder) / (key + ".wav")
                with wave.open(str(source), "rb") as original, wave.open(str(path), "wb") as part:
                    part.setparams(original.getparams())
                    part.setnframes(end - start)
                    original.setpos(start)
                    remaining = end - start
                    progress(f"准备 ASR 分段 {key}/{len(bounds)}")
                    while remaining:
                        raw = original.readframes(min(remaining, rate * 30))
                        if not raw:
                            raise RuntimeError("分段期间音频长度发生变化")
                        part.writeframesraw(raw)
                        remaining -= len(raw) // 2
                worker = DashScopeTranscriber(self.settings, self.opener, self.uploader, self.ffmpeg)
                segments = worker._transcribe_one(path, lambda message: progress(f"ASR {key}/{len(bounds)} · {message}"),
                                                  (end - start) / rate, vocabulary, resume=saved, save_resume=save)
                metadata = dict(worker.last_metadata)
                for field in ("asr_audio_path", "source_audio_path"):
                    metadata.pop(field, None)
                save({"segments": segments, "metadata": metadata})
                return segments, metadata

        progress(f"长录播分成 {len(bounds)} 个 ASR 任务，每段最长 2 小时，同时处理 2 段")
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="asr-chunk") as pool:
            pending, results, index = {}, [None] * len(bounds), 0
            try:
                while index < len(bounds) or pending:
                    while len(pending) < 2 and index < len(bounds):
                        pending[pool.submit(run_chunk, index)] = index
                        index += 1
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        results[pending.pop(future)] = future.result()
            finally:
                for future in pending:
                    future.cancel()
        segments, audio_types, non_speech, jobs = [], [], [], []
        previous_edge = []
        for index, ((first, last), (items, meta)) in enumerate(zip(bounds, results, strict=False)):
            start, end = first / rate, last / rate
            left, right = edges[index] / rate, edges[index + 1] / rate
            timeline = [{"original_start": start, "original_end": end, "trimmed_start": 0, "trimmed_end": end - start}]
            next_edge = []
            for segment in remap_trimmed_segments(items, timeline, duration):
                if segment.get("speaker_id") not in ("", None):
                    segment["speaker_id"] = f"{index + 1}:{segment['speaker_id']}"
                # Only compare overlapping jobs. Identical repeated speech in
                # one job (or at disjoint times) keeps its separate timestamps.
                duplicate = next((old for old in previous_edge
                                  if segment["start"] < old["end"] and old["start"] < segment["end"]
                                  and str(old.get("text", "")).strip() == str(segment.get("text", "")).strip()), None) if segment["start"] < left + 1 else None
                if duplicate is not None:
                    previous_edge.remove(duplicate)
                    a, b = min(duplicate["start"], segment["start"]), max(duplicate["end"], segment["end"])
                    if segment["end"] - segment["start"] > duplicate["end"] - duplicate["start"]:
                        duplicate.update(segment)
                    duplicate.update(start=a, end=b)
                    continue
                segments.append(segment)
                if segment["end"] > right - 1:
                    next_edge.append(segment)
            previous_edge = next_edge
            for name, output in (("audio_types", audio_types), ("cloud_non_speech_intervals", non_speech)):
                for item in meta.get(name, []):
                    a, b = max(left, item["start"] + start), min(right, item["end"] + start)
                    if b > a:
                        output.append({**item, "start": a, "end": b})
            jobs.append({"start": start, "end": end, "task_id": meta.get("task_id", ""), "cloud_audio_metrics": meta.get("cloud_audio_metrics", {})})
        self.last_cloud_metrics = {"original_duration_seconds": duration}
        if all("usage_duration_seconds" in job["cloud_audio_metrics"] for job in jobs):
            self.last_cloud_metrics["usage_duration_seconds"] = sum(job["cloud_audio_metrics"]["usage_duration_seconds"] for job in jobs)
        self.last_audio_types = merge_audio_intervals(audio_types)
        self.last_metadata = {k: v for k, v in results[0][1].items() if k not in {"task_id", "audio_timeline", "audio_filter_result"}}
        self.last_metadata.update(asr_chunks=jobs, asr_audio_path=str(source), source_audio_path=str(source), audio_types=self.last_audio_types,
                                  cloud_audio_metrics=self.last_cloud_metrics, cloud_non_speech_intervals=merge_audio_intervals(non_speech),
                                  audio_filtered=any(meta.get("audio_filtered") for _, meta in results), task_recovered=any(meta.get("task_recovered") for _, meta in results))
        state_path.unlink(missing_ok=True)
        return sorted(segments, key=lambda item: (item["start"], item["end"]))

    def _transcribe_one(self, audio_path: Path, progress: Callable[[str], None], duration: float | None, vocabulary: dict[str, int] | None,
                        *, resume: dict | None = None, save_resume: Callable[[dict | None], None] | None = None) -> list[dict[str, Any]]:
        if not audio_path.exists() or audio_path.stat().st_size == 0:
            raise RuntimeError("ASR 音频文件为空")
        progress = progress or (lambda _message: None)
        self.last_audio_types = []
        self.last_cloud_metrics = {}
        self.last_metadata = {}
        try:
            self.last_audio_types = self.detector.detect(audio_path, progress)
        except Exception as exc:
            # The detector is explicitly auxiliary; cloud ASR must continue.
            progress(f"音频类型检测失败，继续使用原始音频：{_redact_secret(exc)}")
        timeline: list[dict[str, float]] = []
        asr_audio_path = audio_path
        filter_asr = bool(getattr(self.settings, "audio_type_filter_asr", False))
        known_audio_types = [normalize_audio_type(item.get("audio_type")) for item in self.last_audio_types]
        has_speech = any(label == "speech" for label in known_audio_types)
        has_non_speech = any(label in {"music", "noise", "noEnergy", "nonSpeech"} for label in known_audio_types)
        if filter_asr and self.last_audio_types and has_non_speech and not has_speech:
            # An explicit speech-only request should not send a song-only file
            # to ASR and then mistake lyrics for spoken highlights.
            self.last_metadata = {
                "provider": "dashscope",
                "model": normalize_dashscope_model(self.settings.dashscope_model),
                "model_capabilities": dashscope_model_capabilities(self.settings.dashscope_model),
                "task_id": "",
                "language_hints": configured_dashscope_languages(self.settings),
                "language_hints_effective": configured_dashscope_languages(self.settings)[: dashscope_language_hint_limit(self.settings.dashscope_model)],
                "language": str(self.settings.dashscope_language or "").strip(),
                "diarization_enabled": bool(self.settings.dashscope_diarization_enabled and dashscope_model_supports_diarization(self.settings.dashscope_model)),
                "speaker_count_requested": normalize_speaker_count(self.settings.dashscope_speaker_count) if dashscope_model_supports_diarization(self.settings.dashscope_model) else 0,
                "audio_event_detection_enabled": bool(self.settings.dashscope_audio_event_detection_enabled),
                "audio_event_source": (
                    "dashscope_rich_tags"
                    if dashscope_model_supports_rich_events(self.settings.dashscope_model)
                    else f"dashscope_content_duration+{self.detector.last_engine}"
                ),
                "cloud_audio_metrics": {},
                "cloud_non_speech_intervals": [],
                "audio_detector": self.detector.last_engine,
                "audio_types": self.last_audio_types,
                "asr_audio_path": str(audio_path),
                "audio_filtered": True,
                "audio_filter_result": "no_speech",
            }
            self._clear_task_checkpoint(asr_audio_path)
            self._clear_task_checkpoint(asr_audio_path.with_suffix(".upload.mp3"))
            progress("音频类型识别结果为歌曲/噪声，未提交 speech-only ASR 任务")
            return []
        if filter_asr and self.ffmpeg and self.last_audio_types and has_non_speech:
            filtered_path = audio_path.with_suffix(".speech.wav")
            try:
                progress("过滤歌曲/噪声，仅保留 speech 区间后再提交 ASR…")
                timeline = self.ffmpeg.extract_speech_audio(audio_path, filtered_path, self.last_audio_types)
                asr_audio_path = filtered_path
            except Exception as exc:
                timeline = []
                asr_audio_path = audio_path
                progress(f"音乐过滤未启用，回退原始音频：{_redact_secret(exc)}")
        upload_audio_path = asr_audio_path
        if self.ffmpeg and self.settings.dashscope_temporary_upload and asr_audio_path.suffix.lower() == ".wav":
            compressed_path = asr_audio_path.with_suffix(".upload.mp3")
            reuse_compressed = False
            try:
                reuse_compressed = compressed_path.exists() and compressed_path.stat().st_size > 0 and compressed_path.stat().st_mtime_ns >= asr_audio_path.stat().st_mtime_ns
            except OSError:
                reuse_compressed = False
            if reuse_compressed:
                upload_audio_path = compressed_path
            else:
                try:
                    progress("压缩 ASR 音频，减少长录播上传体积…")
                    upload_audio_path = self.ffmpeg.compress_asr_audio(asr_audio_path, compressed_path)
                except Exception as exc:
                    # WAV remains a valid DashScope input when an FFmpeg build
                    # lacks libmp3lame; the cloud path must stay usable.
                    upload_audio_path = asr_audio_path
                    progress(f"MP3 压缩不可用，继续上传 WAV：{_redact_secret(exc)}")
        checkpoint = resume if save_resume else self._load_task_checkpoint(upload_audio_path)
        recovered = False
        task_id = ""
        if checkpoint and checkpoint.get("task_id"):
            task_id = str(checkpoint.get("task_id") or "")
            saved_timeline = checkpoint.get("timeline")
            if isinstance(saved_timeline, list) and saved_timeline:
                timeline = [item for item in saved_timeline if isinstance(item, dict)]
            progress(f"发现未完成的 DashScope ASR 任务，尝试恢复（{task_id}）…")
            try:
                task_response = self._poll(task_id, progress)
                recovered = True
            except RuntimeError as exc:
                message = str(exc)
                if (
                    "任务失败" in message
                    or "CANCELED" in message
                    or "CANCELLED" in message
                    or "FAILED" in message
                    or "HTTP 404" in message
                    or "InvalidTask" in message
                ):
                    self._clear_task_checkpoint(upload_audio_path)
                    if save_resume:
                        save_resume(None)
                    task_id = ""
                    progress("上次 DashScope 任务已失败，重新提交音频")
                else:
                    # Keep the checkpoint for the next manual re-run; do not
                    # create a second paid task while the first may still run.
                    raise
        if not recovered:
            if self.settings.dashscope_temporary_upload:
                public_url = self._upload_audio(upload_audio_path, progress)
            else:
                template = str(self.settings.dashscope_public_audio_url or "").strip()
                if not template:
                    raise RuntimeError("未启用临时上传；请填写自有公开音频 URL 模板，或重新启用临时 OSS")
                placeholder = "{filename}"
                encoded_name = urllib.parse.quote(upload_audio_path.name)
                public_url = template.replace(placeholder, encoded_name)
                if placeholder not in template and not public_url.endswith(encoded_name):
                    separator = "&" if "?" in public_url else "/"
                    public_url = public_url.rstrip("/") + separator + encoded_name
            if not public_url:
                raise RuntimeError("未启用 DashScope 临时上传，当前没有可供云端访问的音频地址")
            task_id, submit_response = self._submit(public_url, progress, vocabulary)
            if task_id:
                if save_resume:
                    save_resume({"task_id": task_id, "timeline": timeline})
                else:
                    self._save_task_checkpoint(upload_audio_path, task_id, timeline)
            task_response = submit_response if not task_id else self._poll(task_id, progress)
        result_url = find_dashscope_result_url(task_response)
        result_response = self._fetch_result(result_url) if result_url else task_response
        trimmed_duration = timeline[-1]["trimmed_end"] if timeline else duration
        # Task metadata and the downloaded result complement each other.  Feed
        # both through the deduplicating extractor so a gateway that echoes the
        # same transcript in both responses is counted once, while a duration
        # field present in only one response is still retained.
        metrics_payload = result_response if result_response is task_response else {"task": task_response, "result": result_response}
        cloud_metrics = extract_dashscope_content_metrics(metrics_payload, trimmed_duration)
        service_audio_events: list[dict[str, Any]] = []
        if bool(self.settings.dashscope_audio_event_detection_enabled):
            service_audio_events = extract_dashscope_audio_events(task_response, trimmed_duration)
            if result_response is not task_response:
                service_audio_events.extend(extract_dashscope_audio_events(result_response, trimmed_duration))
        service_audio_events = merge_audio_intervals(service_audio_events)
        if timeline and service_audio_events:
            service_audio_events = remap_trimmed_intervals(service_audio_events, timeline, duration)
        combined_audio_types = merge_audio_intervals(self.last_audio_types + service_audio_events)
        parser_audio_types = (
            [{"start": item["trimmed_start"], "end": item["trimmed_end"], "audio_type": "speech", "confidence": 1.0} for item in timeline]
            if timeline
            else combined_audio_types
        )
        segments = parse_dashscope_transcription(
            result_response,
            duration=trimmed_duration,
            audio_types=parser_audio_types,
            include_rich_events=bool(self.settings.dashscope_audio_event_detection_enabled),
        )
        cloud_non_speech = []
        if "content_duration_seconds" in cloud_metrics:
            # Build the gap map while segments are still on the trimmed
            # timeline; it is remapped together with the transcript below.
            cloud_non_speech = build_cloud_non_speech_intervals(segments, trimmed_duration or 0.0, cloud_metrics)
        if timeline:
            segments = remap_trimmed_segments(segments, timeline, duration)
            if cloud_non_speech:
                cloud_non_speech = remap_trimmed_intervals(cloud_non_speech, timeline, duration)
        if cloud_non_speech:
            combined_audio_types = merge_audio_intervals(combined_audio_types + cloud_non_speech)
        for segment in segments:
            # A sentence surviving DashScope's content-duration gate is a
            # cloud-confirmed speech item.  Keep the flag alongside the local
            # music/noise classifier result so downstream review can tell the
            # two decisions apart.
            segment["cloud_speech"] = True
            if normalize_audio_type(segment.get("audio_type")) in {"music", "noise", "noEnergy"} and self.detector.last_engine != "none":
                segment["audio_type_source"] = self.detector.last_engine
            else:
                segment.setdefault("audio_type_source", "dashscope_content_duration")
        self.last_cloud_metrics = cloud_metrics
        self.last_audio_types = combined_audio_types
        self._clear_task_checkpoint(upload_audio_path)
        self.last_metadata = {
            "provider": "dashscope",
            "model": normalize_dashscope_model(self.settings.dashscope_model),
            "model_capabilities": dashscope_model_capabilities(self.settings.dashscope_model),
            "task_id": task_id,
            "language_hints": configured_dashscope_languages(self.settings),
            "language_hints_effective": configured_dashscope_languages(self.settings)[: dashscope_language_hint_limit(self.settings.dashscope_model)],
            "diarization_enabled": bool(self.settings.dashscope_diarization_enabled and dashscope_model_supports_diarization(self.settings.dashscope_model)),
            "speaker_count_requested": normalize_speaker_count(self.settings.dashscope_speaker_count) if dashscope_model_supports_diarization(self.settings.dashscope_model) else 0,
            "audio_event_detection_enabled": bool(self.settings.dashscope_audio_event_detection_enabled),
            "audio_event_source": (
                "dashscope_rich_tags"
                if dashscope_model_supports_rich_events(self.settings.dashscope_model)
                else f"dashscope_content_duration+{self.detector.last_engine}"
            ),
            "cloud_audio_metrics": cloud_metrics,
            "cloud_non_speech_intervals": cloud_non_speech,
            "language": str(self.settings.dashscope_language or "").strip(),
            "audio_detector": self.detector.last_engine,
            "audio_types": self.last_audio_types,
            "asr_audio_path": str(upload_audio_path),
            "source_audio_path": str(audio_path),
            "audio_filtered": bool(timeline),
            "audio_timeline": timeline,
            "task_recovered": recovered,
        }
        if not segments:
            progress("DashScope 任务完成，但没有解析到带时间戳的语音片段")
        return segments


class Transcriber:
    def __init__(self, settings: Settings, ffmpeg: FFmpeg | None = None):
        self.settings = settings
        self.dashscope = DashScopeTranscriber(settings, ffmpeg=ffmpeg)
        self.last_metadata: dict[str, Any] = {}

    def transcribe(self, media_path: Path, progress: Callable[[str], None], duration: float | None = None, vocabulary: dict[str, int] | None = None) -> list[dict[str, Any]]:
        provider = self.settings.transcription_provider.strip().lower() or "dashscope"
        if provider in ("none", "关闭"):
            self.last_metadata = {"provider": "none"}
            return []
        if provider == "local":
            from streamclip.asr.local import transcribe_local
            self.last_metadata = {"provider": "local", "model": LOCAL_ASR_MODEL, "diarization_enabled": False,
                                  "speech_detector": "Silero VAD", "glossary_hotword_count": 0}
            return transcribe_local(media_path, progress, duration)
        if provider == "moss":
            from streamclip.asr.moss import transcribe_moss
            self.last_metadata = {"provider": "moss", "model": MOSS_ASR_MODEL, "diarization_enabled": True,
                                  "timestamp_granularity": "sentence", "glossary_hotword_count": 0}
            return transcribe_moss(media_path, progress, duration)
        if provider in ("dashscope", "aliyun", "阿里云", "云端", "", "auto", "whisper"):
            try:
                segments = self.dashscope.transcribe(media_path, progress, duration, vocabulary)
                self.last_metadata = dict(self.dashscope.last_metadata)
                return segments
            except Exception as exc:
                progress(f"DashScope 转写失败：{_redact_secret(exc, self.dashscope._api_key())}")
                raise
        raise RuntimeError(f"不支持的转写方式：{provider}。请在“语音与 AI”中选择识别方式。")
