"""Subtitle files and verified transcripts."""
from __future__ import annotations

import json
import math
import re
from bisect import bisect_left
from pathlib import Path
from hikami_glossary import _correction_matcher
from streamclip.asr.audio import _as_number, _normalize_language, normalize_audio_type
from streamclip.recording_files import recording_sidecar
from typing import Any
from streamclip.common import asr_timeline_signature, text_display_units


def wrap_subtitle_text(value: str, max_units: float = 22.0) -> str:
    """Wrap a cue for 720p playback while preserving every character."""
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split()).strip()
    if not text or text_display_units(text) <= max_units:
        return text
    lines: list[str] = []
    remaining = text
    punctuation = "，。！？；：、,.!?;: "
    while remaining:
        current = 0.0
        split_at = len(remaining)
        for index, character in enumerate(remaining, 1):
            current += 0.55 if ord(character) < 128 else 1.0
            if current > max_units:
                candidates = [position for position in range(max(1, index - 6), index) if remaining[position - 1] in punctuation]
                split_at = candidates[-1] if candidates else max(1, index - 1)
                break
        line = remaining[:split_at].strip()
        if not line:
            line = remaining[:1]
            split_at = 1
        lines.append(line)
        remaining = remaining[split_at:].strip()
    return "\n".join(lines)


def build_srt_from_segments(segments: list[dict[str, Any]], include_labels: bool = True, wrap_units: float = 0.0) -> str:
    """Create a standard SRT sidecar, optionally retaining analysis labels."""
    blocks: list[str] = []
    index = 1
    for segment in segments:
        try:
            start = max(0.0, float(segment.get("start", 0)))
            end = max(start + 0.01, float(segment.get("end", start)))
        except (TypeError, ValueError):
            continue
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        if include_labels:
            labels: list[str] = []
            speaker = segment.get("speaker_id")
            if speaker not in (None, ""):
                labels.append(f"说话人{speaker}")
            language = _normalize_language(segment.get("language"))
            if language:
                labels.append(language)
            audio_type = normalize_audio_type(segment.get("audio_type"))
            if audio_type in {"music", "noise", "noEnergy", "nonSpeech"}:
                labels.append({"music": "音乐", "noise": "噪声", "noEnergy": "静音", "nonSpeech": "非语音"}[audio_type])
            events = segment.get("audio_events")
            if isinstance(events, list):
                for event in events:
                    event_text = str(event or "").strip()
                    if event_text and event_text not in labels:
                        labels.append(event_text)
            emotions = segment.get("emotions")
            if isinstance(emotions, list):
                for emotion in emotions:
                    emotion_text = str(emotion or "").strip()
                    if emotion_text and emotion_text not in labels:
                        labels.append(emotion_text)
            if labels:
                text = "".join(f"[{label}]" for label in labels) + " " + text
        if wrap_units > 0:
            text = wrap_subtitle_text(text, wrap_units)
        blocks.append(f"{index}\n{_format_srt_timestamp(start)} --> {_format_srt_timestamp(end)}\n{text}\n")
        index += 1
    return "\n".join(blocks)


def _subtitle_spelling(text: str, rules: list[tuple[str, str]]) -> tuple[str, list[float]]:
    """Map display boundaries back to the raw ASR text, interpolating only inside replacements."""
    pattern, replacements = _correction_matcher(tuple(rules))
    pieces: list[str] = []
    offsets: list[float] = []
    cursor = 0
    for match in pattern.finditer(text):
        target = replacements.get(match[0], match[0])
        if target == match[0]:
            continue
        target = " ".join(target.split())
        pieces.extend((text[cursor:match.start()], target))
        offsets.extend(range(cursor, match.start()))
        offsets.extend(match.start() + i * len(match[0]) / len(target) for i in range(len(target)))
        cursor = match.end()
    if not pieces:
        return text, []
    pieces.append(text[cursor:])
    offsets.extend(range(cursor, len(text) + 1))
    return "".join(pieces), offsets


def _split_subtitle_cues(segment: dict[str, Any], start: float, end: float,
                         rules: list[tuple[str, str]] | None = None) -> list[dict[str, Any]]:
    """Split display cues on clauses, pauses and length without changing ASR text."""
    text = re.sub(r"[^\S\n]+", " ", str(segment.get("text") or "").replace("\r", "\n")).strip()
    if not text:
        return []
    words: list[tuple[int, int, float, float]] = []
    cursor = 0
    raw_words = segment.get("words")
    for word in raw_words if isinstance(raw_words, list) else []:
        if not isinstance(word, dict):
            words = []
            break
        value = " ".join(str(word.get("text") or "").split())
        if not any(character.isalnum() for character in value):
            continue  # Punctuation remains in the sentence, including untimed punctuation tokens.
        left = text.find(value, cursor)
        word_start, word_end = _as_number(word.get("start")), _as_number(word.get("end"))
        if (left < 0 or any(character.isalnum() for character in text[cursor:left])
                or word_start is None or word_end is None or word_end <= word_start
                or word_end <= start or word_start >= end
                or (words and word_start < words[-1][3] - 0.001)):
            words = []
            break
        cursor = left + len(value)
        words.append((left, cursor, max(start, word_start), min(end, word_end)))
    if any(character.isalnum() for character in text[cursor:]):
        words = []

    # Match words before correcting names. A longer spelling must not shift later speech.
    raw_length = len(text)
    text, offsets = _subtitle_spelling(text, rules) if rules else (text, [])
    boundaries = {0, len(text)}
    # Keep decimal numbers and times together, and closing quotes with their clause.
    for match in re.finditer(r'''(?:[，。！？；：!?;\n]+|[,.:](?!\d))[”’」』）》"']*''', text):
        boundaries.add(match.end())
    for previous, current in zip(words, words[1:], strict=False):
        if current[2] - previous[3] >= 1.0:
            boundaries.add(bisect_left(offsets, current[0]) if offsets else current[0])
    ordered = sorted(boundaries)
    cues: list[dict[str, Any]] = []
    word_index = 0
    for left, right in zip(ordered, ordered[1:], strict=False):
        for line in wrap_subtitle_text(text[left:right], 18.0).splitlines():
            cue_left = text.index(line, left, right)
            cue_right = cue_left + len(line)
            left = cue_right
            if cues and not any(character.isalnum() for character in line):
                cues[-1]["text"] += line
                continue
            # Legacy/incomplete word data only permits a character-proportional estimate;
            # re-transcribe to obtain accurate word timing. Never discard unmatched text.
            if offsets:
                cue_left, cue_right = offsets[cue_left], offsets[cue_right]
            cue_start = start + (end - start) * cue_left / raw_length
            cue_end = start + (end - start) * cue_right / raw_length
            if words:
                while word_index < len(words) and words[word_index][1] <= cue_left:
                    word_index += 1
                last_index = word_index
                while last_index + 1 < len(words) and words[last_index + 1][0] < cue_right:
                    last_index += 1
                if word_index < len(words) and words[word_index][0] < cue_right:
                    first, last = words[word_index], words[last_index]
                    cue_start = first[2] + (first[3] - first[2]) * max(0, cue_left - first[0]) / (first[1] - first[0])
                    cue_end = last[2] + (last[3] - last[2]) * min(last[1] - last[0], cue_right - last[0]) / (last[1] - last[0])
            cues.append({"start": cue_start, "end": cue_end, "text": line})
    return cues


def build_clip_srt(segments: list[dict[str, Any]], clip_start: float, clip_end: float,
                   rules: list[tuple[str, str]] | None = None) -> str:
    """Build sentence-by-sentence subtitles, then intersect with the clip timeline."""
    start_limit = max(0.0, float(clip_start))
    end_limit = max(start_limit, float(clip_end))
    clipped: list[dict[str, Any]] = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        try:
            start = float(segment.get("start", 0.0))
            end = float(segment.get("end", start))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end) or end <= start or end <= start_limit or start >= end_limit:
            continue
        for cue in _split_subtitle_cues(segment, start, end, rules):
            cue_start = round(max(start_limit, cue["start"]) - start_limit, 3)
            cue_end = round(min(end_limit, cue["end"]) - start_limit, 3)
            # The SRT writer has a 10 ms minimum; skip slivers instead of extending past the clip.
            if cue_end - cue_start < 0.01:
                continue
            clipped.append({"start": cue_start, "end": cue_end, "text": cue["text"]})
    clipped.sort(key=lambda cue: (cue["start"], cue["end"]))
    return build_srt_from_segments(clipped, include_labels=False)


def load_transcript_segments(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    raw = payload.get("segments") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def asr_intermediate_suffixes() -> set[str]:
    suffixes = set()
    for audio in (".asr.wav", ".vad.asr.wav", ".asr.speech.wav", ".vad.asr.speech.wav"):
        suffixes.update((audio, audio + ".timeline.json", audio + ".dashscope-task.json", audio + ".chunks.json"))
        compressed = audio.removesuffix(".wav") + ".upload.mp3"
        suffixes.update((compressed, compressed + ".dashscope-task.json"))
    return suffixes


def load_verified_transcript(source: Path, transcript_path: Path) -> dict[str, Any]:
    saved = json.loads(transcript_path.read_text(encoding="utf-8"))
    metadata = saved.get("asr_metadata") if isinstance(saved, dict) else None
    if (not isinstance(metadata, dict)
            or metadata.get("audio_timeline_signature") != asr_timeline_signature(source)):
        raise RuntimeError("已有转写未验证音视频时间轴，或源录播已改变；请先重新识别语音，不要复用旧转写。原文件已保留。")
    return saved


def recording_transcript_path(record: dict[str, Any]) -> Path:
    source = Path(str(record.get("path") or ""))
    configured = str(record.get("transcript_path") or "").strip()
    if not configured:
        return recording_sidecar(source, ".transcript.json")
    path = Path(configured)
    return path if path.is_absolute() else source.parent / path


def can_reuse_transcript(record: dict[str, Any]) -> bool:
    try:
        return bool(load_verified_transcript(Path(record["path"]), recording_transcript_path(record)).get("segments"))
    except (OSError, ValueError, UnicodeError, RuntimeError):
        return False


def _format_srt_timestamp(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
