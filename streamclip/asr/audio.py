"""Speech, voice activity and timestamp normalization."""
from __future__ import annotations

import json
import math
import os
import re
import struct
import subprocess
import wave
from pathlib import Path
from streamclip.config import Settings
from streamclip.media.ffmpeg import FFmpeg
from typing import Any
from collections.abc import Callable, Iterable
from streamclip.common import TaskCancelled, _redact_secret, parse_timecode


def parse_silencedetect_output(output: str, duration: float, noise_db: float = -35.0, min_silence: float = 0.8, padding: float = 0.15) -> dict[str, Any]:
    """Parse FFmpeg ``silencedetect`` output into a stable speech timeline."""
    total = max(0.0, float(duration or 0.0))
    threshold = max(0.0, float(min_silence or 0.0))
    pad = max(0.0, float(padding or 0.0))
    silences: list[dict[str, float]] = []
    pending: float | None = None
    for line in str(output or "").splitlines():
        start_match = re.search(r"silence_start:\s*([-+]?\d+(?:\.\d+)?)", line)
        if start_match:
            try:
                pending = max(0.0, float(start_match.group(1)))
            except ValueError:
                pending = None
        end_match = re.search(r"silence_end:\s*([-+]?\d+(?:\.\d+)?).*?silence_duration:\s*([-+]?\d+(?:\.\d+)?)", line)
        if end_match:
            try:
                end = max(0.0, float(end_match.group(1)))
                length = max(0.0, float(end_match.group(2)))
            except ValueError:
                continue
            begin = pending if pending is not None else max(0.0, end - length)
            if end - begin >= threshold:
                silences.append({"start": begin, "end": end, "duration": end - begin})
            pending = None
    if pending is not None and total > pending and total - pending >= threshold:
        silences.append({"start": pending, "end": total, "duration": total - pending})
    # De-duplicate overlapping parser results and clamp to media duration.
    merged: list[list[float]] = []
    for item in sorted(silences, key=lambda row: row["start"]):
        begin = max(0.0, min(total, float(item["start"])))
        end = max(begin, min(total, float(item["end"])))
        if end - begin < threshold:
            continue
        if merged and begin <= merged[-1][1] + 0.01:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([begin, end])
    speech: list[dict[str, float]] = []
    cursor = 0.0
    for begin, end in merged:
        if begin > cursor:
            speech.append({"start": round(max(0.0, cursor - pad), 3), "end": round(min(total, begin + pad), 3)})
        cursor = max(cursor, end)
    if cursor < total:
        speech.append({"start": round(max(0.0, cursor - pad), 3), "end": round(total, 3)})
    speech = [item for item in speech if item["end"] - item["start"] >= 0.1]
    return {
        "duration": round(total, 3),
        "noise_db": float(noise_db),
        "min_silence": threshold,
        "padding": pad,
        "silences": [{"start": round(a, 3), "end": round(b, 3), "duration": round(b - a, 3)} for a, b in merged],
        "speech_intervals": speech,
    }


def _walk_json(value: Any) -> Iterable[Any]:
    """Yield nested JSON objects without assuming one DashScope response shape."""
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _normalize_speaker(value: Any) -> int | str:
    from streamclip.llm.editorial import _pick
    if isinstance(value, dict):
        value = _pick(value, "id", "speaker_id", "speakerId", "name", default="")
    if value is None or value == "":
        return ""
    number = _as_number(value)
    if number is not None and number.is_integer():
        return int(number)
    return str(value).strip()[:64]


def _normalize_language(value: Any) -> str:
    from streamclip.llm.editorial import _pick
    if isinstance(value, dict):
        value = _pick(value, "code", "language", "lang", "name", default="")
    text = str(value or "").strip()
    if not text:
        return ""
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
        "马来语": "ms",
        "菲律宾语": "tl",
        "法语": "fr",
        "德语": "de",
        "西班牙语": "es",
        "葡萄牙语": "pt",
        "俄语": "ru",
        "意大利语": "it",
    }
    return aliases.get(text.casefold(), text[:32])


def infer_text_language(value: Any) -> str:
    """Infer a coarse language code when a provider omits per-sentence LID.

    Fun-ASR's file-transcription result currently does not include a language
    field on every sentence.  The model still performs multilingual
    recognition; this small script-level pass only makes that result visible
    in the timeline and never replaces a language supplied by DashScope.
    """
    text = str(value or "")
    if not text.strip():
        return ""
    scores: dict[str, int] = {
        "zh": 0,
        "ja": 0,
        "ko": 0,
        "en": 0,
        "ru": 0,
        "ar": 0,
        "th": 0,
        "hi": 0,
    }
    for char in text:
        codepoint = ord(char)
        if 0xAC00 <= codepoint <= 0xD7AF:
            scores["ko"] += 1
        elif 0x3040 <= codepoint <= 0x30FF:
            scores["ja"] += 1
        elif 0x4E00 <= codepoint <= 0x9FFF:
            scores["zh"] += 1
        elif 0x0400 <= codepoint <= 0x04FF:
            scores["ru"] += 1
        elif 0x0600 <= codepoint <= 0x06FF:
            scores["ar"] += 1
        elif 0x0E00 <= codepoint <= 0x0E7F:
            scores["th"] += 1
        elif 0x0900 <= codepoint <= 0x097F:
            scores["hi"] += 1
        elif ("A" <= char <= "Z") or ("a" <= char <= "z"):
            scores["en"] += 1
    # Han characters are shared by Chinese and Japanese. Kana-rich sentences
    # usually contain kanji too. These text hints cannot identify an accent.
    if scores["ja"] >= 2 and 2 * scores["ja"] >= scores["zh"]:
        scores["ja"] += scores["zh"]
        scores["zh"] = 0
    elif scores["zh"] and len(set(text).intersection("佢哋唔嘅喺冇咗啲嗰嚟")) >= 2:
        scores["yue"] = scores.pop("zh")
    ranked = sorted(((count, language) for language, count in scores.items()), reverse=True)
    top_count, top_language = ranked[0]
    if top_count == 0:
        return ""
    # A mixed script sentence is common in livestreams (for example Chinese
    # commentary with English game terms).  Preserve that fact instead of
    # pretending the whole sentence is one language.
    second_count = ranked[1][0]
    if second_count >= 2 and second_count >= top_count * 0.25:
        return "mixed"
    return top_language


_EMOTION_ALIASES = {
    "surprised": "surprised",
    "surprise": "surprised",
    "惊讶": "surprised",
    "惊喜": "surprised",
    "neutral": "neutral",
    "平静": "neutral",
    "中性": "neutral",
    "happy": "happy",
    "happiness": "happy",
    "愉快": "happy",
    "开心": "happy",
    "高兴": "happy",
    "sad": "sad",
    "悲伤": "sad",
    "难过": "sad",
    "disgusted": "disgusted",
    "disgust": "disgusted",
    "厌恶": "disgusted",
    "angry": "angry",
    "anger": "angry",
    "愤怒": "angry",
    "生气": "angry",
    "fearful": "fearful",
    "fear": "fearful",
    "恐惧": "fearful",
}


def normalize_emotion(value: Any) -> str:
    """Normalize Qwen3/SenseVoice emotion labels without inventing values."""
    from streamclip.llm.editorial import _pick
    if isinstance(value, dict):
        value = _pick(value, "emotion", "label", "name", "type", "value", default="")
    text = str(value or "").strip()
    if not text:
        return ""
    key = re.sub(r"[\s_\-./]+", "", text.casefold())
    aliases = {re.sub(r"[\s_\-./]+", "", key.casefold()): value for key, value in _EMOTION_ALIASES.items()}
    return str(aliases.get(key, text[:32])).strip()


def _emotion_from_mapping(mapping: Any) -> str:
    from streamclip.llm.editorial import _pick
    if not isinstance(mapping, dict):
        return ""
    direct = normalize_emotion(_pick(mapping, "emotion", "emotion_label", "sentiment", default=""))
    if direct:
        return direct
    annotations = mapping.get("annotations")
    for value in _walk_json(annotations):
        if isinstance(value, dict):
            emotion = normalize_emotion(_pick(value, "emotion", "emotion_label", "sentiment", default=""))
            if emotion:
                return emotion
    return ""


_TIME_MS_KEYS = {
    "begin_time",
    "end_time",
    "begin_ms",
    "end_ms",
    "start_ms",
    "end_time_ms",
    "start_time_ms",
    "timestamp_ms",
}


_TIME_SECOND_KEYS = {"start_sec", "end_sec", "start_seconds", "end_seconds"}


def _time_to_seconds(
    value: Any,
    *,
    milliseconds: bool = False,
    key: str = "",
    duration: float | None = None,
) -> float | None:
    """Convert a DashScope/ina timestamp while tolerating API shape drift.

    ``begin_time``/``end_time`` are milliseconds in DashScope responses;
    generic ``start_time`` fields have appeared in both seconds and
    milliseconds, so a known duration (or a large numeric value) is used to
    infer their unit.  Timecode strings always win over numeric heuristics.
    """
    if value is None:
        return None
    if isinstance(value, str) and ":" in value:
        try:
            return parse_timecode(value)
        except ValueError:
            return None
    number = _as_number(value)
    if number is None:
        return None
    normalized_key = str(key or "").strip().lower()
    if normalized_key in _TIME_MS_KEYS:
        # DashScope's canonical begin_time/end_time and every explicit *_ms
        # field are milliseconds regardless of whether JSON decoded the value
        # as int, float, or numeric text.
        milliseconds = True
    elif normalized_key in _TIME_SECOND_KEYS:
        milliseconds = False
    elif not milliseconds and normalized_key in {"start_time", "end_time", "starttime", "endtime", "timestamp"}:
        # A timestamp that is far beyond the known media duration is almost
        # certainly expressed in milliseconds.  Without duration, 1000 is a
        # conservative boundary that keeps ordinary second offsets intact.
        known_duration = max(0.0, float(duration or 0.0))
        # Integer millisecond timestamps are commonly below five times a
        # long recording's duration (e.g. 1200 ms in a one-hour stream), so
        # use a modest duration ratio plus a conservative absolute threshold.
        limit = max(5.0, known_duration * 1.2) if known_duration else 1000.0
        milliseconds = abs(number) >= limit or abs(number) >= 1000.0
    elif not milliseconds and duration and duration > 0 and abs(number) > duration * 1.2:
        milliseconds = True
    return number / 1000.0 if milliseconds else number


def _extract_time_range(
    mapping: dict[str, Any],
    duration: float | None = None,
    *,
    prefer_milliseconds: bool = False,
) -> tuple[float, float] | None:
    """Read start/end from one result object with explicit key-aware units."""

    canonical_ms = any(key in mapping for key in ("begin_time", "begin_ms", "start_ms", "end_ms", "start_time_ms", "end_time_ms"))

    def pick_time(keys: tuple[str, ...]) -> float | None:
        for key in keys:
            if key in mapping and mapping[key] is not None:
                effective_key = key
                # Compatible endpoints often use start_time/end_time in
                # seconds, while DashScope's begin_time/end_time pair is ms.
                # Treat an unaccompanied end_time as part of the generic pair.
                if key == "end_time" and not canonical_ms and "start_time" in mapping:
                    effective_key = "start_time"
                # Generic ``start_time``/``end_time`` fields are seen in both
                # seconds and milliseconds.  Small decimal values (1.0,
                # 2.5) are overwhelmingly seconds; event APIs normally use
                # integer millisecond offsets.  Keep the explicit *_ms and
                # begin_time keys authoritative above.
                generic_value = _as_number(mapping[key])
                force_ms = (
                    prefer_milliseconds
                    and effective_key in {"start_time", "end_time", "startTime", "endTime", "timestamp"}
                    and generic_value is not None
                    and abs(generic_value) >= 100.0
                )
                return _time_to_seconds(mapping[key], key=effective_key, duration=duration, milliseconds=force_ms)
        return None

    start = pick_time(("start", "start_sec", "start_seconds", "start_time", "startTime", "start_ms", "begin", "begin_time", "begin_ms"))
    end = pick_time(("end", "end_sec", "end_seconds", "end_time", "endTime", "end_ms", "finish", "end_time_ms"))
    if start is None or end is None:
        return None
    if not math.isfinite(start) or not math.isfinite(end):
        return None
    return start, end


def _audio_type_for_interval(intervals: list[dict[str, Any]], start: float, end: float) -> tuple[str, float]:
    if not intervals or end <= start:
        return "unknown", 0.0
    overlap_by_label: dict[str, float] = {}
    for item in intervals:
        try:
            left = max(start, float(item.get("start", 0)))
            right = min(end, float(item.get("end", 0)))
        except (TypeError, ValueError):
            continue
        if right <= left:
            continue
        label = normalize_audio_type(item.get("audio_type") or item.get("label"))
        overlap_by_label[label] = overlap_by_label.get(label, 0.0) + right - left
    if not overlap_by_label:
        return "unknown", 0.0
    # A livestream often has background music underneath speech.  Prefer a
    # meaningful speech overlap when it covers a material part of the sentence
    # instead of relabelling the whole sentence as music merely because the
    # backing track lasts a little longer.  Pure music/noise intervals still
    # win when no speech evidence is present.
    speech_overlap = overlap_by_label.get("speech", 0.0)
    if speech_overlap > 0:
        other_overlap = max((value for label, value in overlap_by_label.items() if label != "speech"), default=0.0)
        sentence_span = max(0.01, end - start)
        if speech_overlap >= max(sentence_span * 0.25, other_overlap * 0.4):
            return "speech", min(1.0, speech_overlap / sentence_span)
    label, overlap = max(overlap_by_label.items(), key=lambda pair: pair[1])
    return label, min(1.0, overlap / max(0.01, end - start))


def extract_dashscope_content_metrics(raw: Any, duration: float | None = None) -> dict[str, Any]:
    """Extract DashScope's model-side speech/non-speech accounting.

    The non-real-time API exposes ``properties.original_duration_in_milliseconds``
    and ``transcripts[].content_duration_in_milliseconds``.  The latter is the
    duration the model judged to contain speech; music, silence and noise are
    rejected from the ASR transcript and are not billed as speech content.
    """
    from streamclip.llm.editorial import _pick
    original_ms: list[float] = []
    # A result can be wrapped more than once (for example output.result plus
    # the downloaded JSON).  Keep the largest value per channel rather than
    # summing duplicate wrappers.  DashScope's request uses channel [0], while
    # the per-channel map also keeps multi-track responses auditable.
    content_by_channel: dict[str, float] = {}
    usage_seconds: list[float] = []
    channels: set[str] = set()
    for obj in _walk_json(raw):
        if not isinstance(obj, dict):
            continue
        properties = obj.get("properties")
        if isinstance(properties, dict):
            value = _as_number(_pick(properties, "original_duration_in_milliseconds", "original_duration_ms", "duration_ms"))
            if value is not None and value >= 0:
                original_ms.append(value)
            raw_channels = properties.get("channels")
            if isinstance(raw_channels, list):
                channels.update(str(item) for item in raw_channels if item not in (None, ""))
        value = _as_number(_pick(obj, "content_duration_in_milliseconds", "content_duration_ms"))
        if value is not None and value >= 0:
            channel = _pick(obj, "channel_id", "channelId", default="__default__")
            if isinstance(channel, (dict, list)) or channel in (None, ""):
                channel = "__default__"
            channel_key = str(channel)
            content_by_channel[channel_key] = max(content_by_channel.get(channel_key, 0.0), value)
        channel = _pick(obj, "channel_id", "channelId")
        if channel not in (None, "") and not isinstance(channel, (dict, list)):
            channels.add(str(channel))
        usage = obj.get("usage")
        if isinstance(usage, dict):
            seconds = _as_number(_pick(usage, "duration", "seconds", "audio_seconds"))
            if seconds is not None and seconds >= 0:
                usage_seconds.append(seconds)
    original_seconds = max(original_ms) / 1000.0 if original_ms else max(0.0, float(duration or 0.0))
    content_seconds = sum(content_by_channel.values()) / 1000.0 if content_by_channel else None
    if original_seconds <= 0 and content_seconds is not None:
        # This is only a defensive fallback for gateway responses that omit
        # ``properties.original_duration_in_milliseconds`` entirely.
        original_seconds = max(content_seconds, max(0.0, float(duration or 0.0)))
    if content_seconds is not None and original_seconds > 0:
        content_seconds = min(original_seconds, max(0.0, content_seconds))
    non_speech_seconds = None
    if content_seconds is not None and original_seconds > 0:
        non_speech_seconds = max(0.0, original_seconds - content_seconds)
    result: dict[str, Any] = {
        "source": "dashscope",
        "speech_detection": "model_content_duration",
        "original_duration_seconds": round(original_seconds, 3),
    }
    if content_seconds is not None:
        result["content_duration_seconds"] = round(content_seconds, 3)
    if non_speech_seconds is not None:
        result["rejected_non_speech_seconds"] = round(non_speech_seconds, 3)
        result["content_ratio"] = round(content_seconds / original_seconds, 4) if original_seconds else 0.0
    if usage_seconds:
        result["usage_duration_seconds"] = round(max(usage_seconds), 3)
    if channels:
        result["channels"] = sorted(channels)
    if content_by_channel:
        result["content_duration_by_channel_seconds"] = {
            key: round(value / 1000.0, 3) for key, value in sorted(content_by_channel.items())
        }
    return result


def build_cloud_non_speech_intervals(
    segments: list[dict[str, Any]],
    duration: float,
    metrics: dict[str, Any] | None = None,
    minimum_gap: float = 0.5,
) -> list[dict[str, Any]]:
    """Represent gaps rejected by DashScope without guessing music vs noise."""
    try:
        minimum_gap = max(0.05, float(minimum_gap))
    except (TypeError, ValueError, OverflowError):
        minimum_gap = 0.5
    total = max(0.0, float(duration or 0.0))
    if total <= 0 and metrics:
        total = max(0.0, float(metrics.get("original_duration_seconds") or 0.0))
    if total <= 0:
        return []
    ranges: list[tuple[float, float]] = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        try:
            start = max(0.0, min(total, float(segment.get("start", 0.0))))
            end = max(start, min(total, float(segment.get("end", start))))
        except (TypeError, ValueError):
            continue
        if end > start:
            ranges.append((start, end))
    ranges.sort()
    if not ranges:
        # No timestamped sentence means the location of a rejected portion is
        # unknown.  Only mark the complete file when the cloud model reports
        # zero speech; otherwise leave it as unknown instead of inventing a
        # music/noise interval across the entire recording.
        content_seconds = _as_number((metrics or {}).get("content_duration_seconds"))
        if content_seconds is not None and content_seconds <= 0.01 and total >= minimum_gap:
            return [{"start": 0.0, "end": round(total, 3), "audio_type": "nonSpeech", "confidence": 0.6, "source": "dashscope_noise_rejection"}]
        return []
    merged: list[list[float]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    gaps: list[dict[str, Any]] = []
    cursor = 0.0
    for start, end in merged:
        if start - cursor >= minimum_gap:
            gaps.append({"start": round(cursor, 3), "end": round(start, 3), "audio_type": "nonSpeech", "confidence": 0.6, "source": "dashscope_noise_rejection"})
        cursor = max(cursor, end)
    if total - cursor >= minimum_gap:
        gaps.append({"start": round(cursor, 3), "end": round(total, 3), "audio_type": "nonSpeech", "confidence": 0.6, "source": "dashscope_noise_rejection"})
    return gaps


def summarize_speakers(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build compact per-speaker duration/language statistics for the UI."""
    aggregate: dict[str, dict[str, Any]] = {}
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        speaker = _normalize_speaker(segment.get("speaker_id"))
        if speaker in (None, ""):
            continue
        key = str(speaker)
        try:
            start = float(segment.get("start", 0.0))
            end = float(segment.get("end", start))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            continue
        item = aggregate.setdefault(key, {"speaker_id": speaker, "segments": 0, "duration_seconds": 0.0, "characters": 0, "languages": set()})
        item["segments"] += 1
        item["duration_seconds"] += end - start
        item["characters"] += len(str(segment.get("text") or "").strip())
        language = _normalize_language(segment.get("language"))
        if language:
            item["languages"].add(language)
    result: list[dict[str, Any]] = []
    for item in aggregate.values():
        result.append({
            "speaker_id": item["speaker_id"],
            "segments": int(item["segments"]),
            "duration_seconds": round(float(item["duration_seconds"]), 3),
            "characters": int(item["characters"]),
            "languages": sorted(str(value) for value in item["languages"]),
        })
    result.sort(key=lambda value: (-float(value["duration_seconds"]), str(value["speaker_id"])))
    return result


def normalize_audio_type(value: Any) -> str:
    from streamclip.llm.editorial import _pick
    if isinstance(value, dict):
        value = _pick(value, "label", "name", "type", "event_type", "audio_type", default="")
    label = re.sub(r"[\s_\-./]+", "", str(value or "").strip().casefold())
    aliases = {
        "speech": "speech",
        "voice": "speech",
        "talk": "speech",
        "spoken": "speech",
        "humanvoice": "speech",
        "语音": "speech",
        "讲话": "speech",
        "人声": "speech",
        "music": "music",
        "song": "music",
        "singing": "music",
        "sing": "music",
        "bgm": "music",
        "backgroundmusic": "music",
        "instrumental": "music",
        "歌曲": "music",
        "音乐": "music",
        "伴奏": "music",
        "唱歌": "music",
        "歌唱": "music",
        "背景音乐": "music",
        "noise": "noise",
        "environmentalnoise": "noise",
        "applause": "noise",
        "clap": "noise",
        "laughter": "noise",
        "laugh": "noise",
        "crowd": "noise",
        "cheering": "noise",
        "噪声": "noise",
        "噪音": "noise",
        "杂音": "noise",
        "掌声": "noise",
        "笑声": "noise",
        "noenergy": "noEnergy",
        "silence": "noEnergy",
        "silent": "noEnergy",
        "静音": "noEnergy",
        "无能量": "noEnergy",
        "nonspeech": "nonSpeech",
        "nonvoice": "nonSpeech",
        "rejected": "nonSpeech",
        "nonspoken": "nonSpeech",
        "非语音": "nonSpeech",
        "拒识": "nonSpeech",
        "none": "unknown",
    }
    if label in aliases:
        return aliases[label]
    if any(token in label for token in ("music", "song", "singing", "歌曲", "音乐", "伴奏")):
        return "music"
    if any(token in label for token in ("nonspeech", "nonvoice", "rejected", "nonspoken", "非语音", "拒识")):
        return "nonSpeech"
    if any(token in label for token in ("speech", "voice", "spoken", "talk", "语音", "讲话", "人声")):
        return "speech"
    if any(token in label for token in ("noise", "applause", "clap", "laughter", "crowd", "cheer", "噪", "掌声", "笑声")):
        return "noise"
    if any(token in label for token in ("noenergy", "silence", "silent", "静音", "无能量")):
        return "noEnergy"
    return "unknown"


# SenseVoice places rich information in the transcript itself, for example
# ``<|Speech|>...<|/Speech|>`` and ``<|BGM|>...<|/BGM|>``.  Keep the parser
# dependency-free so a Fun-ASR installation can still consume a SenseVoice
# result (and so event labels survive future API response-shape changes).
_RICH_TAG_RE = re.compile(r"<\|/?([A-Za-z][A-Za-z0-9_ -]*)\|>")


_RICH_EVENT_ALIASES = {
    "speech": "speech",
    "voice": "speech",
    "spoken": "speech",
    "bgm": "music",
    "music": "music",
    "song": "music",
    "singing": "music",
    "instrumental": "music",
    "applause": "applause",
    "clap": "applause",
    "laughter": "laughter",
    "laugh": "laughter",
    "noise": "noise",
    "nonspeech": "nonSpeech",
    "rejected": "nonSpeech",
    "noenergy": "noEnergy",
    "silence": "noEnergy",
}


_RICH_EMOTION_TAGS = {"neutral", "happy", "angry", "sad", "fear", "disgust", "surprise"}


def _rich_tag_key(value: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(value or "").strip().casefold())


def parse_rich_audio_text(value: Any) -> tuple[str, str, list[str], list[str]]:
    """Strip SenseVoice tags and return text, audio type, events and emotions."""

    raw = str(value or "")
    events: list[str] = []
    emotions: list[str] = []
    for match in _RICH_TAG_RE.finditer(raw):
        token = _rich_tag_key(match.group(1))
        if not token:
            continue
        # Closing tags carry no semantic event of their own.
        if match.group(0).startswith("<|/"):
            continue
        event = _RICH_EVENT_ALIASES.get(token)
        if event and event not in events:
            events.append(event)
        if token in _RICH_EMOTION_TAGS:
            emotion = normalize_emotion(token)
            if emotion and emotion not in emotions:
                emotions.append(emotion)
    cleaned = _RICH_TAG_RE.sub(" ", raw)
    # SenseVoice occasionally leaves a doubled space around tags.  Collapse
    # ASCII whitespace without touching CJK punctuation or user text.
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if "speech" in events:
        audio_type = "speech"
    elif "music" in events:
        audio_type = "music"
    elif "applause" in events or "laughter" in events or "noise" in events:
        audio_type = "noise"
    elif "noEnergy" in events:
        audio_type = "noEnergy"
    else:
        audio_type = "unknown"
    return cleaned, audio_type, events, emotions


class AudioTypeDetector:
    """Classify speech/music/noise before ASR.

    Hikami-Go uses inaSpeechSegmenter for this step.  The same optional runner
    is supported here, with a dependency-free energy/periodicity classifier as
    a conservative fallback so a missing TensorFlow install never blocks ASR.
    """

    def __init__(self, settings: Settings, ffmpeg: FFmpeg | None = None):
        self.settings = settings
        self.ffmpeg = ffmpeg
        self.last_engine = "none"

    def detect(self, audio_path: Path, progress: Callable[[str], None]) -> list[dict[str, Any]]:
        if not self.settings.audio_type_detection:
            self.last_engine = "none"
            return []
        mode = str(self.settings.audio_type_detector or "auto").strip().lower()
        if mode in {"none", "off", "关闭"}:
            self.last_engine = "none"
            return []
        if mode in {"auto", "ina", "inaspeechsegmenter"}:
            try:
                result = self._detect_ina(audio_path, progress)
                if result:
                    self.last_engine = "ina-smn"
                    return result
            except TaskCancelled:
                raise
            except Exception as exc:
                progress(f"inaSpeechSegmenter 不可用，改用轻量音频分类：{_redact_secret(exc)}")
                if mode in {"ina", "inaspeechsegmenter"}:
                    # Explicit ina mode still falls back, as requested by the
                    # Hikami-Go behavior; callers retain a usable ASR result.
                    pass
        if mode in {"auto", "energy", "ina", "inaspeechsegmenter"}:
            try:
                progress("分析音频类型（语音/歌曲/噪声）…")
                result = self._detect_energy(audio_path, self.settings.audio_type_min_segment)
                self.last_engine = "energy" if result else "none"
                return result
            except Exception as exc:
                progress(f"轻量音频分类失败，保留原始音频：{_redact_secret(exc)}")
        self.last_engine = "none"
        return []

    def _detect_ina(self, audio_path: Path, progress: Callable[[str], None]) -> list[dict[str, Any]]:
        from app import runtime_root
        python = self.settings.ina_python or ("python.exe" if os.name == "nt" else "python3")
        script = self.settings.ina_script
        if script:
            script_path = Path(script)
            if not script_path.is_absolute():
                script_path = runtime_root() / script_path
        else:
            script_path = self.settings.data_path / "ina_segmenter_runner.py"
            if not script_path.exists():
                # Do not create a runner or start a second Python process on
                # every recording when inaSpeechSegmenter is not installed.
                # An explicit interpreter/script still opts in to the full
                # Hikami-Go-compatible classifier.
                if self.settings.ina_python:
                    script_path.parent.mkdir(parents=True, exist_ok=True)
                    script_path.write_text(_INA_RUNNER_SOURCE, encoding="utf-8")
                else:
                    try:
                        import importlib.util

                        installed = importlib.util.find_spec("inaSpeechSegmenter") is not None
                    except (ImportError, AttributeError, ValueError):
                        installed = False
                    if not installed:
                        raise RuntimeError("未安装 inaSpeechSegmenter；可在设置中指定 ina_python，或使用 energy 分类")
                    script_path.parent.mkdir(parents=True, exist_ok=True)
                    script_path.write_text(_INA_RUNNER_SOURCE, encoding="utf-8")
        if not script_path.exists():
            raise RuntimeError(f"找不到 inaSpeechSegmenter 脚本：{script_path}")
        output_path = audio_path.with_suffix(audio_path.suffix + ".ina.json")
        command = [python, str(script_path), "--input", str(audio_path), "--output", str(output_path), "--ffmpeg", self.settings.ffmpeg_path]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if self.ffmpeg:
            completed = self.ffmpeg._execute(command, max(60, int(self.settings.dashscope_timeout)))
        else:
            completed = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(60, int(self.settings.dashscope_timeout)), creationflags=creationflags,
            )
        if completed.returncode != 0:
            output_path.unlink(missing_ok=True)
            detail = (completed.stderr or completed.stdout or "").strip()[-500:]
            raise RuntimeError(f"inaSpeechSegmenter 执行失败：{detail}")
        try:
            payload = json.loads(output_path.read_text(encoding="utf-8"))
        finally:
            output_path.unlink(missing_ok=True)
        raw_items = payload.get("segments") if isinstance(payload, dict) else payload
        result = normalize_audio_intervals(raw_items)
        minimum = max(0.1, float(self.settings.audio_type_min_segment or 0.6))
        result = [item for item in result if float(item["end"]) - float(item["start"]) >= minimum]
        if result:
            progress(f"音频类型识别完成：{len(result)} 段（inaSpeechSegmenter）")
        return result

    @staticmethod
    def _detect_energy(audio_path: Path, minimum_segment: float = 0.6) -> list[dict[str, Any]]:
        with wave.open(str(audio_path), "rb") as source:
            rate = max(1, int(source.getframerate()))
            channels = max(1, int(source.getnchannels()))
            width = int(source.getsampwidth())
            if width not in {1, 2, 3, 4}:
                raise RuntimeError(f"不支持的 WAV 位深：{width}")
            frame_size = max(1, int(rate * 0.5))
            intervals: list[dict[str, Any]] = []
            offset = 0.0
            while True:
                raw = source.readframes(frame_size)
                if not raw:
                    break
                samples = _decode_pcm_mono(raw, width, channels)
                if not samples:
                    break
                label, confidence = classify_audio_frame(samples, rate)
                end = offset + len(samples) / rate
                if end - offset >= 0.1:
                    intervals.append({"start": round(offset, 3), "end": round(end, 3), "audio_type": label, "confidence": round(confidence, 3)})
                offset = end
        minimum = max(0.1, float(minimum_segment or 0.6))
        merged = merge_audio_intervals(intervals, gap=0.15)
        return [item for item in merged if float(item["end"]) - float(item["start"]) >= minimum]


_INA_RUNNER_SOURCE = r'''from __future__ import annotations
import argparse, json
from pathlib import Path
from inaSpeechSegmenter import Segmenter

parser = argparse.ArgumentParser()
parser.add_argument("--input", required=True)
parser.add_argument("--output", required=True)
parser.add_argument("--ffmpeg", default="ffmpeg")
args = parser.parse_args()
segmenter = Segmenter(vad_engine="smn", detect_gender=False, ffmpeg=args.ffmpeg, batch_size=256)
segments = [{"label": str(label), "start_ms": round(float(start) * 1000), "end_ms": round(float(end) * 1000)} for label, start, end in segmenter(args.input)]
target = Path(args.output)
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text(json.dumps({"engine": "ina-smn", "segments": segments}, ensure_ascii=False), encoding="utf-8")
'''


def _decode_pcm_mono(raw: bytes, width: int, channels: int) -> list[float]:
    if width == 2:
        values = struct.unpack("<" + "h" * (len(raw) // 2), raw[: len(raw) - len(raw) % 2])
        scale = 32768.0
        stride = channels
        return [sum(values[index : index + stride]) / stride / scale for index in range(0, len(values), stride)]
    # 8/24/32-bit PCM is uncommon for the generated ASR file; decode it here
    # so the detector remains useful when users point it at imported WAV files.
    step = width * channels
    result: list[float] = []
    for frame_start in range(0, len(raw) - step + 1, step):
        total = 0.0
        for channel in range(channels):
            begin = frame_start + channel * width
            chunk = raw[begin : begin + width]
            if width == 1:
                value = chunk[0] - 128
                scale = 128.0
            elif width == 3:
                value = int.from_bytes(chunk + (b"\xff" if chunk[2] & 0x80 else b"\x00"), "little", signed=True)
                scale = 8388608.0
            else:
                value = int.from_bytes(chunk, "little", signed=True)
                scale = 2147483648.0
            total += value / scale
        result.append(total / channels)
    return result


def classify_audio_frame(samples: list[float], rate: int) -> tuple[str, float]:
    if not samples:
        return "noEnergy", 1.0
    rate = max(1, int(rate or 1))
    mean_square = sum(sample * sample for sample in samples) / len(samples)
    rms = math.sqrt(max(0.0, mean_square))
    db = 20.0 * math.log10(max(rms, 1e-8))
    if db < -52.0:
        return "noEnergy", min(1.0, (-db - 52.0) / 20.0)
    crossings = sum(1 for left, right in zip(samples, samples[1:], strict=False) if (left < 0) != (right < 0)) / max(1, len(samples) - 1)
    # Autocorrelation at musical and speech pitch periods.  A strong, stable
    # tonal period plus low zero-crossing rate is a conservative music cue;
    # borderline frames remain speech so spoken content is never discarded.
    downsample = max(1, len(samples) // 512)
    reduced = samples[::downsample][:512]
    peak = 0.0
    energy = sum(value * value for value in reduced)
    if energy > 1e-9 and len(reduced) > 24:
        effective_rate = max(1.0, rate / downsample)
        min_lag = max(2, int(effective_rate / 800))
        max_lag = min(len(reduced) - 2, int(effective_rate / 60))
        for lag in range(min_lag, max_lag + 1):
            left_energy = sum(reduced[index] * reduced[index] for index in range(lag, len(reduced)))
            right_energy = sum(reduced[index - lag] * reduced[index - lag] for index in range(lag, len(reduced)))
            denominator = math.sqrt(max(1e-12, left_energy * right_energy))
            correlation = sum(reduced[index] * reduced[index - lag] for index in range(lag, len(reduced))) / denominator
            peak = max(peak, correlation)
    # A short-time spectral-flatness estimate separates broadband noise from
    # voiced speech/music without adding numpy or another runtime dependency.
    sampled = samples[:: max(1, len(samples) // 128)][:128]
    flatness = 1.0
    if len(sampled) >= 32:
        magnitudes: list[float] = []
        n = len(sampled)
        for bin_index in range(1, min(16, n // 2)):
            real = 0.0
            imag = 0.0
            for index, sample in enumerate(sampled):
                angle = 2.0 * math.pi * bin_index * index / n
                real += sample * math.cos(angle)
                imag -= sample * math.sin(angle)
            magnitudes.append(math.sqrt(real * real + imag * imag) + 1e-12)
        if magnitudes:
            flatness = math.exp(sum(math.log(value) for value in magnitudes) / len(magnitudes)) / (sum(magnitudes) / len(magnitudes))
    # Periodic, low-crossing frames are a useful conservative music cue.  Do
    # not gate this on the coarse spectral-flatness estimate: decimation can
    # alias a perfectly tonal 220--440 Hz frame outside the inspected bins.
    if peak >= 0.82 and crossings < 0.12 and db > -42.0:
        return "music", min(1.0, 0.55 + (peak - 0.82) * 2.0)
    if crossings > 0.34 and flatness > 0.58 and db > -48.0:
        return "noise", min(1.0, 0.55 + min(0.4, (flatness - 0.58) * 1.5))
    return "speech", min(1.0, 0.45 + min(0.5, max(0.0, db + 52.0) / 20.0))


def normalize_audio_intervals(raw: Any) -> list[dict[str, Any]]:
    from streamclip.llm.editorial import _pick
    if isinstance(raw, dict):
        raw = raw.get("segments") or raw.get("intervals") or []
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        time_range = _extract_time_range(item)
        if time_range is None:
            continue
        start, end = time_range
        if end <= start:
            continue
        label = normalize_audio_type(_pick(item, "audio_type", "event_type", "event", "label", "type", "name"))
        confidence = _as_number(item.get("confidence")) or 0.0
        result.append({"start": round(max(0.0, start), 3), "end": round(max(0.0, end), 3), "audio_type": label, "confidence": round(max(0.0, min(1.0, confidence)), 3)})
    return merge_audio_intervals(result)


def merge_audio_intervals(intervals: list[dict[str, Any]], gap: float = 0.2) -> list[dict[str, Any]]:
    valid: list[dict[str, Any]] = []
    for item in intervals:
        if not isinstance(item, dict):
            continue
        try:
            start = float(item.get("start", 0))
            end = float(item.get("end", 0))
        except (TypeError, ValueError):
            continue
        if math.isfinite(start) and math.isfinite(end) and end > start:
            valid.append(item)
    ordered = sorted(valid, key=lambda item: float(item["start"]))
    merged: list[dict[str, Any]] = []
    for item in ordered:
        confidence = _as_number(item.get("confidence")) or 0.0
        raw_events = item.get("events", item.get("event", []))
        if isinstance(raw_events, str):
            raw_events = [raw_events]
        events = [str(event).strip() for event in raw_events if event not in (None, "") and str(event).strip()] if isinstance(raw_events, list) else []
        current = {"start": round(float(item["start"]), 3), "end": round(float(item["end"]), 3), "audio_type": normalize_audio_type(item.get("audio_type")), "confidence": max(0.0, min(1.0, confidence))}
        source = str(item.get("source") or "").strip()
        if source:
            current["source"] = source[:80]
        if events:
            current["events"] = list(dict.fromkeys(events))
        if merged and current["audio_type"] == merged[-1]["audio_type"] and current["start"] - float(merged[-1]["end"]) <= gap:
            merged[-1]["end"] = round(max(float(merged[-1]["end"]), current["end"]), 3)
            merged[-1]["confidence"] = round(max(float(merged[-1].get("confidence") or 0.0), current["confidence"]), 3)
            if current.get("events"):
                combined = list(merged[-1].get("events") or []) + list(current["events"])
                merged[-1]["events"] = list(dict.fromkeys(combined))
            if current.get("source") and not merged[-1].get("source"):
                merged[-1]["source"] = current["source"]
        else:
            merged.append(current)
    return merged


def remap_trimmed_segments(segments: list[dict[str, Any]], timeline: list[dict[str, float]], original_duration: float | None = None) -> list[dict[str, Any]]:
    """Map ASR timestamps from concatenated speech audio to the source timeline."""
    if not timeline:
        return segments
    result: list[dict[str, Any]] = []
    original_limit = max(0.0, float(original_duration or 0.0))
    ordered_timeline = sorted(
        (
            item
            for item in timeline
            if isinstance(item, dict)
            and _as_number(item.get("trimmed_start")) is not None
            and _as_number(item.get("trimmed_end")) is not None
            and _as_number(item.get("original_start")) is not None
            and _as_number(item.get("original_end")) is not None
            and float(item.get("trimmed_end")) > float(item.get("trimmed_start"))
            and float(item.get("original_end")) >= float(item.get("original_start"))
        ),
        key=lambda item: float(item["trimmed_start"]),
    )
    if not ordered_timeline:
        return segments

    def map_point(value: float, is_end: bool = False) -> float:
        value = max(0.0, value)
        for _index, item in enumerate(ordered_timeline):
            left = float(item["trimmed_start"])
            right = float(item["trimmed_end"])
            # At a trim boundary a start belongs to the next kept interval,
            # while an end belongs to the interval that just ended.  This
            # avoids assigning a sentence start to the previous clip's tail.
            in_interval = left <= value < right or (is_end and left <= value <= right)
            if in_interval:
                mapped = float(item["original_start"]) + max(0.0, min(value, right) - left)
                return min(original_limit, mapped) if original_limit else mapped
            if value < left:
                return float(item["original_start"])
        return float(ordered_timeline[-1]["original_end"])

    for segment in segments:
        try:
            start = float(segment.get("start", 0.0))
            end = float(segment.get("end", start))
        except (TypeError, ValueError):
            result.append(segment)
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            result.append(segment)
            continue
        mapped_start = map_point(max(0.0, start))
        mapped_end = map_point(max(start, end), True)
        if mapped_end <= mapped_start:
            mapped_end = mapped_start + 0.05
        if original_limit:
            mapped_start = min(original_limit, mapped_start)
            mapped_end = min(original_limit, mapped_end)
            if mapped_end <= mapped_start:
                mapped_end = min(original_limit, mapped_start + 0.05)
        copied = dict(segment)
        copied["start"] = round(mapped_start, 2)
        copied["end"] = round(mapped_end, 2)
        words = segment.get("words")
        if isinstance(words, list):
            mapped_words: list[dict[str, Any]] = []
            for word in words:
                if not isinstance(word, dict):
                    continue
                try:
                    word_start = float(word.get("start"))
                    word_end = float(word.get("end", word_start))
                except (TypeError, ValueError):
                    mapped_words.append(dict(word))
                    continue
                if not math.isfinite(word_start) or not math.isfinite(word_end):
                    mapped_words.append(dict(word))
                    continue
                mapped_word_start = map_point(max(0.0, word_start))
                mapped_word_end = map_point(max(word_start, word_end), True)
                if mapped_word_end <= mapped_word_start:
                    mapped_word_end = mapped_word_start + 0.01
                mapped_word = dict(word)
                mapped_word["start"] = round(mapped_word_start, 3)
                mapped_word["end"] = round(mapped_word_end, 3)
                mapped_words.append(mapped_word)
            if mapped_words:
                copied["words"] = mapped_words
        result.append(copied)
    result.sort(key=lambda item: (_as_number(item.get("start")) or 0.0, _as_number(item.get("end")) or 0.0))
    return result


def remap_trimmed_intervals(
    intervals: list[dict[str, Any]],
    timeline: list[dict[str, float]],
    original_duration: float | None = None,
) -> list[dict[str, Any]]:
    """Map audio-event intervals back to the original recording timeline.

    Unlike a transcript sentence, an event interval can straddle two kept
    chunks after VAD/audio filtering.  Mapping its two endpoints as one line
    would incorrectly paint the removed gap (often a song or silence) as the
    event.  Split at every trimmed chunk boundary and map each piece
    independently; the resulting intervals never invent time outside the
    original recording.
    """

    if not timeline:
        return intervals
    original_limit = max(0.0, float(original_duration or 0.0))
    ordered_timeline = sorted(
        (
            item
            for item in timeline
            if isinstance(item, dict)
            and _as_number(item.get("trimmed_start")) is not None
            and _as_number(item.get("trimmed_end")) is not None
            and _as_number(item.get("original_start")) is not None
            and _as_number(item.get("original_end")) is not None
        ),
        key=lambda item: float(item["trimmed_start"]),
    )
    if not ordered_timeline:
        return intervals
    if original_limit <= 0:
        original_limit = max(float(item["original_end"]) for item in ordered_timeline)

    mapped: list[dict[str, Any]] = []
    for item in intervals:
        if not isinstance(item, dict):
            continue
        try:
            start = float(item.get("start", 0.0))
            end = float(item.get("end", start))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            continue
        pieces: list[tuple[float, float]] = []
        for chunk in ordered_timeline:
            trimmed_start = float(chunk["trimmed_start"])
            trimmed_end = float(chunk["trimmed_end"])
            original_start = float(chunk["original_start"])
            original_end = float(chunk["original_end"])
            if trimmed_end <= trimmed_start or original_end < original_start:
                continue
            overlap_start = max(start, trimmed_start)
            overlap_end = min(end, trimmed_end)
            if overlap_end <= overlap_start:
                continue
            mapped_start = original_start + (overlap_start - trimmed_start)
            mapped_end = original_start + (overlap_end - trimmed_start)
            if original_limit:
                mapped_start = min(original_limit, max(0.0, mapped_start))
                mapped_end = min(original_limit, max(mapped_start, mapped_end))
            if mapped_end > mapped_start:
                pieces.append((mapped_start, mapped_end))
        if not pieces:
            # Keep the old clamped behavior for a provider that returns a tiny
            # timestamp just outside the trimmed range.
            pair = remap_trimmed_segments([{"start": start, "end": end}], ordered_timeline, original_duration)
            if pair:
                pieces.append((float(pair[0]["start"]), float(pair[0]["end"])))
        for mapped_start, mapped_end in pieces:
            copied = dict(item)
            copied["start"] = round(mapped_start, 3)
            copied["end"] = round(mapped_end, 3)
            mapped.append(copied)
    return merge_audio_intervals(mapped)
