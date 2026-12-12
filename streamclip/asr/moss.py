"""Offline MOSS transcription. Decode bounded windows in a single CPU session."""
from __future__ import annotations

from array import array
from collections.abc import Callable
from contextlib import contextmanager
import ctypes as c
import math
from pathlib import Path
from typing import Any
import wave

from song_audio import SAMPLE_RATE, SongAudioAnalyzer
from streamclip.asr.audio import infer_text_language
from streamclip.asr.local import _model_dir, inference_slot


# transcribe.h v0.6.0. Check native sizes before allowing any writes into ctypes objects.
class _Backend(c.Structure):
    _fields_ = [("size", c.c_uint64), ("directory", c.c_char_p), ("mask", c.c_uint32)]


class _Load(c.Structure):
    _fields_ = [("size", c.c_uint64), ("backend", c.c_int), ("device", c.c_void_p),
                ("no_mmap", c.c_bool), ("metadata_only", c.c_bool)]


class _Session(c.Structure):
    _fields_ = [("size", c.c_uint64), ("threads", c.c_int), ("kv", c.c_int), ("ctx", c.c_int)]


class _Run(c.Structure):
    _fields_ = [("size", c.c_uint64), ("task", c.c_int), ("timestamps", c.c_int),
                ("pnc", c.c_int), ("itn", c.c_int), ("diarize", c.c_int),
                ("language", c.c_char_p), ("target", c.c_char_p), ("tags", c.c_bool),
                ("family", c.c_void_p), ("drafts", c.c_int), ("vocabulary", c.POINTER(c.c_char_p)),
                ("n_vocabulary", c.c_int), ("prompt", c.c_char_p), ("prefix", c.c_char_p), ("style", c.c_int)]


class _Segment(c.Structure):
    _fields_ = [("size", c.c_uint64), ("start", c.c_int64), ("end", c.c_int64),
                ("first_word", c.c_int), ("n_words", c.c_int), ("first_token", c.c_int),
                ("n_tokens", c.c_int), ("text", c.c_char_p), ("speaker", c.c_int)]


class _Shorten(Exception):
    """The native decoder explicitly rejected or truncated this window."""


@contextmanager
def _decoder():
    from streamclip.asr.moss_models import model_path, moss_asr_installed, runtime_dir

    if not moss_asr_installed(verify=True):
        raise RuntimeError("MOSS 模型缺失或校验失败，请在“语音与 AI”中一键部署或修复。")
    directory = runtime_dir()
    try:
        lib = c.CDLL(str(directory / "transcribe.dll"))
    except OSError as exc:
        raise RuntimeError("MOSS 运行库加载失败，请重新部署或修复。") from exc
    lib.transcribe_version.restype = c.c_char_p
    lib.transcribe_status_string.restype = c.c_char_p
    lib.transcribe_abi_struct_size.restype = c.c_size_t
    if lib.transcribe_version() != b"0.6.0":
        raise RuntimeError("MOSS 运行库版本不匹配，请重新部署。")

    def params(index, name, struct):
        if lib.transcribe_abi_struct_size(index) != c.sizeof(struct):
            raise RuntimeError(f"MOSS 运行库接口不兼容（{name}），请重新部署。")
        value = struct()
        initializer = getattr(lib, f"transcribe_{name}_init")
        initializer.restype = None
        initializer(c.byref(value))
        return value

    def check(status):
        if status == 8:
            raise RuntimeError("MOSS 本地引擎初始化失败，请检查 CPU 支持与模型文件映射，勿禁用内存映射。")
        if status:
            detail = lib.transcribe_status_string(status).decode("utf-8", "replace")
            raise RuntimeError(f"MOSS 本地识别失败（{status}）：{detail}")

    backend = params(15, "backend_init_params", _Backend)
    backend.directory, backend.mask = str(directory).encode(), 1  # CPU only
    check(lib.transcribe_init_backends_ex(c.byref(backend)))
    load = params(0, "model_load_params", _Load)
    load.backend = 1
    options = params(1, "session_params", _Session)
    options.threads, options.ctx = 4, 960
    run = params(2, "run_params", _Run)
    run.diarize = 2
    hints = ("简体中文", "日本語", "ひらがな", "カタカナ", "English", "한국어", "粵語")
    run.vocabulary = (c.c_char_p * len(hints))(*(term.encode() for term in hints))
    run.n_vocabulary = len(hints)
    row = params(6, "segment", _Segment)
    session = c.c_void_p()

    def decode(pcm: bytes, offset: float) -> list[dict[str, Any]]:
        samples = array("f", (value / 32768.0 for value in memoryview(pcm).cast("h")))
        buffer = (c.c_float * len(samples)).from_buffer(samples)
        status = lib.transcribe_run(session, buffer, len(samples), c.byref(run))
        if status in (17, 18, 19):  # input too long, output truncated or repetition guard
            raise _Shorten
        check(status)
        result = []
        for i in range(lib.transcribe_n_segments(session)):
            check(lib.transcribe_get_segment(session, i, c.byref(row)))
            text = (row.text or b"").decode().strip()
            if not any(char.isalnum() for char in text):
                continue
            left = round(offset + max(0, row.start) / 1000, 3)
            right = round(offset + min(len(samples) / SAMPLE_RATE, row.end / 1000), 3)
            if right <= left:
                raise _Shorten
            result.append({"start": left, "end": right, "text": text, "speaker_id": row.speaker or "",
                           "language": infer_text_language(text), "audio_type": "speech"})
        return sorted(result, key=lambda item: item["start"])

    check(lib.transcribe_open(str(model_path()).encode(), c.byref(load), c.byref(options), c.byref(session)))
    try:
        yield decode
    finally:
        lib.transcribe_session_free.restype = None
        lib.transcribe_session_free(session)


def self_test(progress: Callable[[str], None]) -> None:
    with inference_slot(progress), _decoder() as decode:
        try:
            decode(bytes(2 * SAMPLE_RATE), 0)
        except _Shorten:
            raise RuntimeError("MOSS 本地识别自检失败。") from None


def _read(audio, start, stop):
    audio.setpos(start)
    pcm = audio.readframes(stop - start)
    if len(pcm) != (stop - start) * 2:
        raise RuntimeError("MOSS 转写音频不完整，请重新提取。")
    return pcm


def _quiet_cut(audio, lower, upper):
    # Choose the lowest-energy 160 ms near the requested boundary. This is a
    # cut heuristic, not a voice detector: never discard a quiet speaker.
    pcm = memoryview(_read(audio, lower, upper)).cast("h")
    step = SAMPLE_RATE // 25
    index = min(range(2 * step, len(pcm) - 2 * step + 1, step),
                key=lambda i: sum(x * x for x in pcm[i - 2 * step:i + 2 * step:4]))
    return lower + index


def _windows(audio, total, decode, progress):
    # Keep room on both sides for context. On a budget/loop error, discard the
    # incomplete result and retry a shorter span without advancing the clock.
    margin = 3 * SAMPLE_RATE // 4
    start = 0
    while start < total:
        stop = total
        if total - start > 28 * SAMPLE_RATE:
            upper = min(start + 27 * SAMPLE_RATE, total - 8 * SAMPLE_RATE)
            stop = _quiet_cut(audio, upper - 4 * SAMPLE_RATE, upper)
        while True:
            left, right = max(0, start - margin), min(total, stop + margin)
            pcm = _read(audio, left, right)
            try:
                rows = decode(pcm, left / SAMPLE_RATE) if any(pcm) else []
                break
            except _Shorten:
                if stop - start <= 3 * SAMPLE_RATE:
                    raise RuntimeError(f"MOSS 在 {start / SAMPLE_RATE:.1f} 秒处未能返回完整的带时间戳转写。") from None
                mid = (start + stop) // 2
                stop = _quiet_cut(audio, mid - SAMPLE_RATE // 2, mid + SAMPLE_RATE // 2)
                progress("本段语音密集，正在缩短分段重试…")
        # Keep turns that touch this window, including overlapping speakers.
        # Neighbouring decodes can disagree on turn boundaries and punctuation.
        rows = [r for r in rows if r["end"] > start / SAMPLE_RATE and r["start"] < stop / SAMPLE_RATE]
        if rows:
            yield rows
        start = stop
        progress(f"本地识别 · MOSS {start * 100 // total}%")


def _speaker_samples(audio, rows, label):
    # Ignore simultaneous voices and collect several clean turns where possible.
    limit = 6 * SAMPLE_RATE
    times = sorted({r[key] for r in rows for key in ("start", "end")})
    pcm = bytearray()
    for left, right in zip(times, times[1:], strict=False):
        speakers = {r["speaker_id"] for r in rows if r["start"] < right and r["end"] > left}
        if speakers == {label}:
            start = round(left * SAMPLE_RATE)
            stop = min(audio.getnframes(), round(right * SAMPLE_RATE), start + limit - len(pcm) // 2)
            pcm.extend(_read(audio, start, stop))
            if len(pcm) >= 2 * limit:
                break
    return bytes(pcm)


def _link_speakers(audio, blocks, progress):
    # MOSS restarts numbering on every invocation and can assign a second
    # local ID to a returning voice. Never merge simultaneously active IDs.
    analyzer = SongAudioAnalyzer(_model_dir(), "")
    profiles = {}
    previous = {}
    next_id = 1
    for i, rows in enumerate(blocks):
        if i % 10 == 0:
            progress(f"正在关联说话人 · {i + 1}/{len(blocks)}")
        labels = list(dict.fromkeys(r["speaker_id"] for r in rows if r["speaker_id"]))
        vectors = {}
        for label in labels:
            pcm = _speaker_samples(audio, rows, label)
            if len(pcm) >= 3 * SAMPLE_RATE // 2:
                vectors[label] = analyzer._embedding(pcm)
        matches = []
        for label, vector in vectors.items():
            for speaker, (profile, last_seen) in profiles.items():
                if not vector or not profile:
                    continue
                similarity = sum(x * y for x, y in zip(vector, profile, strict=True))
                # Be more conservative with voices absent from recent windows.
                if similarity >= (0.36 if i - last_seen <= 2 else 0.44):
                    matches.append((similarity, label, speaker))
        mapping = {}

        def overlaps(label, speaker, rows=rows, mapping=mapping):
            return any(
                a["start"] < b["end"] and b["start"] < a["end"]
                for a in rows if a["speaker_id"] == label
                for b in rows if mapping.get(b["speaker_id"]) == speaker
            )

        for score, label, speaker in sorted(matches, reverse=True):
            if label in mapping:
                continue
            if speaker not in mapping.values() or (score >= 0.55 and not overlaps(label, speaker)):
                mapping[label] = speaker
        for label in labels:
            vector = vectors.get(label, ())
            if label not in mapping and vector:
                # New voices have no historical profile yet. Match clean audio
                # directly, including split labels in the very first window.
                score, speaker = max((
                    (sum(x * y for x, y in zip(vector, vectors[other], strict=True)), candidate)
                    for other, candidate in mapping.items()
                    if candidate and vectors.get(other) and not overlaps(label, candidate)
                ), default=(0, None))
                if score >= 0.40:
                    mapping[label] = speaker
            if label not in mapping:
                # A brief interjection alone is insufficient evidence for a new
                # identity. Retain its text even when we cannot assign the voice.
                prior = previous.get(label)
                if prior in profiles and prior not in mapping.values() and (not vector or not profiles[prior][0]):
                    mapping[label] = prior
                elif not vector and i:
                    mapping[label] = ""
                    continue
                else:
                    mapping[label] = next_id
                    next_id += 1
            speaker = mapping[label]
            old, _ = profiles.pop(speaker, ((), 0))
            if vector and old:
                vector = tuple(2 * x + y for x, y in zip(old, vector, strict=True))
                norm = math.sqrt(sum(v * v for v in vector))
                vector = tuple(v / norm for v in vector)
            profiles[speaker] = vector or old, i
        # Bound work on long recordings with many one-off callers. A voice
        # returning after 64 other speakers may receive a new anonymous ID.
        while len(profiles) > 64:
            del profiles[next(iter(profiles))]
        for row in rows:
            if row["speaker_id"]:
                row["speaker_id"] = mapping[row["speaker_id"]]
        previous = mapping


def _stitch(prior, row):
    """Reconcile same-speaker turns decoded twice across a window boundary."""
    before, after = ("".join(filter(str.isalnum, r["text"])) for r in (prior, row))
    overlap = min(prior["end"], row["end"]) - max(prior["start"], row["start"])
    if overlap < 0:
        return False
    # A clipped tail may disagree on its first syllable. Only treat it as
    # redundant when it shares both timing and a substantial prefix or suffix.
    shorter = min(prior["end"] - prior["start"], row["end"] - row["start"])
    n = max(3, math.ceil(min(len(before), len(after)) * 2 / 3))
    if overlap >= 0.5 * shorter and (after in before or before in after
                                    or before[:n] == after[:n] or before[-n:] == after[-n:]):
        if len(after) > len(before):
            prior["text"] = row["text"]
            prior["language"] = infer_text_language(row["text"])
        prior["start"] = min(prior["start"], row["start"])
        prior["end"] = max(prior["end"], row["end"])
        return True
    # A continuous phrase may straddle the two context margins.
    # A cut can also introduce a different leading syllable. Require a
    # substantial exact suffix to tolerate such a mismatch.
    for n in range(min(len(before), len(after)), 1, -1):
        if (overlap > 0 and before.endswith(after[:n])) or (n >= 6 and before[-n:] in after[:n + 2]):
            consumed = after.index(before[-n:]) + n
            indices = [k for k, ch in enumerate(row["text"]) if ch.isalnum()]
            prior["text"] = prior["text"].rstrip("。，！？,!? ") + row["text"][indices[consumed - 1] + 1:]
            prior["end"] = max(prior["end"], row["end"])
            prior["language"] = infer_text_language(prior["text"])
            return True
    # Conflicting words cannot be aligned reliably. Keep both, sharing the
    # overlap so one person's subtitles do not cover one another.
    if prior["start"] < row["start"] < prior["end"] < row["end"]:
        prior["end"] = row["start"] = round((prior["end"] + row["start"]) / 2, 3)
    return False


def _join(blocks):
    merged = []
    previous = []
    for rows in blocks:
        current = []
        for row in rows:
            for prior in reversed(previous):
                if row["speaker_id"] and prior["speaker_id"] == row["speaker_id"] and _stitch(prior, row):
                    break
            else:
                current.append(row)
        merged.extend(current)
        previous = current
    return sorted(merged, key=lambda r: r["start"])


def transcribe_moss(path: Path, progress: Callable[[str], None], duration: float | None) -> list[dict[str, Any]]:
    with inference_slot(progress), wave.open(str(path), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise ValueError("MOSS 本地识别需要 16 kHz 单声道 PCM16 WAV 音频。")
        total = audio.getnframes()
        if duration and duration > 0:
            total = min(total, round(duration * SAMPLE_RATE))
        progress("正在加载本地 MOSS…")
        with _decoder() as decode:
            blocks = list(_windows(audio, total, decode, progress))
        if not blocks:
            raise RuntimeError("MOSS 未识别到有效语音，请检查音轨。")
        if len(blocks) > 1:
            _link_speakers(audio, blocks, progress)
        return _join(blocks)
