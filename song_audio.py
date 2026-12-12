"""Local audio evidence for automatic song clips."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import cached_property
from hashlib import file_digest
import math
from pathlib import Path
import re
from statistics import median
import subprocess
from threading import Lock, RLock
import unicodedata


SAMPLE_RATE = 16000
WINDOW_SECONDS = 4
WINDOW_BYTES = SAMPLE_RATE * WINDOW_SECONDS * 2
MAX_SONG_SECONDS = 900
TAGGER_MODEL = "ced-mini.int8.onnx"
TAGGER_LABELS = "class_labels_indices.csv"
SPEAKER_MODEL = "campplus.onnx"
ASR_MODEL = "sensevoice.int8.onnx"
ASR_TOKENS = "sensevoice.tokens.txt"
MODEL_DIGESTS = {
    TAGGER_MODEL: "ff29f39f9fbe637f72535160e9d006d61d872fdab0fce838672265b9b38cf946",
    TAGGER_LABELS: "cdd1049833c4b86127c2773ac0d14a2754b6a6d0d1798002ed5c66e699708429",
    SPEAKER_MODEL: "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
    ASR_MODEL: "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    ASR_TOKENS: "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
}


def pcm16_samples(pcm: bytes) -> list[float]:
    from array import array
    import sys

    if len(pcm) % 2:
        raise ValueError("音频须为 16 kHz 单声道 s16le PCM")
    samples = array("h", pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    return [sample / 32768.0 for sample in samples]


@dataclass(frozen=True)
class AudioScores:
    singing: float
    music: float
    speech: float

    @property
    def clear_singing(self) -> bool:
        # A voiceprint from speech over a recording can match the host even when the singer does not.
        return self.singing >= .23 and self.speech < .35 and self.singing > self.speech * 1.35


@dataclass(frozen=True)
class SongVerification:
    confirmed: bool
    reason: str
    speaker_score: float = 0.0
    lyric_coverage: float = 0.0


@dataclass(frozen=True)
class LyricMatch:
    coverage: float
    sections: tuple[tuple[float, ...], ...]
    complete: bool


_LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_LRC_CREDITS = re.compile(
    r"^(?:作[词詞曲]|编曲|編曲|词|詞|曲|制作人|製作人|演唱|原唱|混音|录音|錄音|"
    r"贝斯|吉他|和声|和聲|母带|母帶|发行|發行|企划|出品|lyrics|compos(?:er|ed\s+by))\s*[：:]",
    re.IGNORECASE,
)
_TOKENS = re.compile(r"[a-z0-9]+|[^\W\d_a-z]", re.UNICODE)


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(_TOKENS.findall(unicodedata.normalize("NFKC", text).casefold()))


def _timed_tokens(pieces: list[str], times: list[float], start: float, end: float) -> tuple[tuple[str, ...], tuple[float, ...]]:
    characters = []
    timestamps = []
    for text, time in zip(pieces, times, strict=False):
        if not 0 <= time < end - start:
            continue
        normalized = unicodedata.normalize("NFKC", text).casefold()
        characters.append(normalized)
        timestamps.extend([start + time] * len(normalized))
    tokens = []
    token_times = []
    for match in _TOKENS.finditer("".join(characters)):
        tokens.append(match.group())
        token_times.append(median(timestamps[match.start():match.end()]))
    return tuple(tokens), tuple(token_times)


def _lrc_lines(lrc: str) -> list[tuple[float, tuple[str, ...]]]:
    lines = []
    for line in lrc.splitlines():
        matches = list(_LRC_TIME.finditer(line))
        if not matches:
            continue
        lyric = line[matches[-1].end():].strip()
        if _LRC_CREDITS.match(lyric):
            continue
        tokens = _tokens(lyric)
        if len(tokens) < 2:
            continue
        for match in matches:
            minute, second, fraction = match.groups()
            if int(second) < 60:
                lines.append((int(minute) * 60 + int(second) + float(f"0.{fraction or 0}"), tokens))
    # Lyrics may put repeated timestamps on a single line.
    return sorted(set(lines))


def match_lyrics(
    lrc: str, transcript: Iterable[Mapping[str, object]], start: float, end: float,
) -> LyricMatch:
    """Align transcript in source seconds to ordered lyric lines, with repeated refrains optional."""
    lines = _lrc_lines(lrc)
    introduced = {}
    for time, line in lines:
        introduced.setdefault(line, time)
    unique = list(introduced)
    empty = LyricMatch(0.0, ((), (), ()), False)
    if len(unique) < 6 or lines[-1][0] - lines[0][0] < 25:
        return empty

    observations = []
    for cue in transcript:
        try:
            begin, finish = float(cue["start"]), float(cue["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(begin) and math.isfinite(finish) and start <= begin < finish <= end):
            continue
        words = _tokens(str(cue.get("text") or ""))[:200]
        if not words:
            continue
        timestamps = cue.get("_token_times")
        if (
            isinstance(timestamps, tuple)
            and len(timestamps) == len(words)
            and all(isinstance(time, (int, float)) and begin <= time <= finish for time in timestamps)
        ):
            observations.append((begin, words, timestamps))
        else:
            step = (finish - begin) / len(words)
            observations.append((begin, words, tuple(begin + (index + 0.5) * step for index in range(len(words)))))
    observations.sort()
    observed = []
    times = []
    for _, words, timestamps in observations:
        observed.extend(words)
        times.extend(timestamps)
    if not observed:
        return empty

    reference = []
    line_offsets = [0]
    for _, tokens in lines:
        reference.extend(tokens)
        line_offsets.append(len(reference))
    # Bound a malformed LRC or transcript before the quadratic worst case of SequenceMatcher.
    if len(reference) > 5000 or len(observed) > 5000:
        return empty
    aligned = {}
    for match in SequenceMatcher(None, reference, observed, autojunk=False).get_matching_blocks():
        if match.size >= 2:
            for index in range(match.size):
                aligned[match.a + index] = match.b + index

    hits: dict[tuple[str, ...], list[float]] = {}
    all_hits = []
    for index, (_, line) in enumerate(lines):
        matched_times = [
            times[aligned[offset]]
            for offset in range(line_offsets[index], line_offsets[index + 1])
            if offset in aligned
        ]
        if len(matched_times) < max(2, math.ceil(len(line) * 0.65)):
            continue
        # One recognized line should fit in a contiguous sung phrase.
        if max(matched_times) - min(matched_times) > 14:
            continue
        lyric_time = median(matched_times)
        hits.setdefault(line, []).append(lyric_time)
        all_hits.append(lyric_time)

    coverage = len(hits) / len(unique)
    blocks = [unique[len(unique) * part // 3:len(unique) * (part + 1) // 3] for part in range(3)]
    block_coverage = [sum(line in hits for line in block) / len(block) for block in blocks]
    opening = any(line in hits for _, line in lines[:2])
    closing = any(line in hits for _, line in lines[-2:])

    # Only the first occurrence of a line introduces new structure. A repeat elsewhere can
    # support that line, but missing an entire run of unique lyrics indicates an omitted verse.
    missing_times = []
    missing_section = False
    for line, time in introduced.items():
        if line in hits:
            missing_times.clear()
            continue
        missing_times.append(time)
        if len(missing_times) >= 3 and (len(missing_times) >= 4 or time - missing_times[0] >= 8):
            missing_section = True
            break

    # Sample independent audio in the beginning, middle and end of the actual performance.
    # An omitted repeat can shift lyric positions relative to the album version.
    sections = [[], [], []]
    if all_hits:
        first_hit, last_hit = min(all_hits), max(all_hits)
        for time in all_hits:
            part = min(2, int(3 * (time - first_hit) / max(last_hit - first_hit, 1)))
            sections[part].append(time)
    reference_span = lines[-1][0] - lines[0][0]
    complete = (
        coverage >= 0.72
        and len(hits) >= 6
        and opening
        and closing
        and min(block_coverage) >= 0.50
        and not missing_section
        and all(sections)
        and max(all_hits) - min(all_hits) >= max(20.0, reference_span * 0.50)
    )
    return LyricMatch(coverage, tuple(tuple(sorted(section)) for section in sections), complete)


class SongAudioAnalyzer:
    def __init__(self, model_dir: Path, ffmpeg_path: str):
        self.model_dir = Path(model_dir)
        self.ffmpeg_path = str(ffmpeg_path)
        self._model_signatures = {}
        # Multiple rooms share this analyzer. Serialize each native session independently.
        self._integrity_lock = Lock()
        self._tagger_lock = RLock()
        self._speaker_lock = RLock()
        self._recognizer_lock = RLock()

    @cached_property
    def _runtime(self):
        try:
            import sherpa_onnx
        except (ImportError, OSError) as exc:
            raise RuntimeError("歌切本地推理运行库 sherpa-onnx 未安装或无法加载") from exc
        return sherpa_onnx

    def _model(self, name: str) -> str:
        path = self.model_dir / name
        try:
            with self._integrity_lock:
                info = path.stat()
                signature = (info.st_size, info.st_mtime_ns)
                if self._model_signatures.get(name) != signature:
                    with path.open("rb") as source:
                        if file_digest(source, "sha256").hexdigest() != MODEL_DIGESTS[name]:
                            raise RuntimeError(f"歌切模型 {name} 校验失败，请重新准备模型目录 {self.model_dir}")
                    self._model_signatures[name] = signature
        except OSError as exc:
            raise RuntimeError(f"无法读取歌切模型 {name}，请准备模型目录 {self.model_dir}") from exc
        return str(path)

    def check_ready(self, *, verify: bool = False) -> None:
        self._model(TAGGER_MODEL)
        self._model(TAGGER_LABELS)
        if verify:
            for name in (SPEAKER_MODEL, ASR_MODEL, ASR_TOKENS):
                self._model(name)
        _ = self._runtime

    @cached_property
    def _tagger(self):
        model, labels = self._model(TAGGER_MODEL), self._model(TAGGER_LABELS)
        runtime = self._runtime
        config = runtime.AudioTaggingConfig(
            model=runtime.AudioTaggingModelConfig(ced=model, num_threads=1, provider="cpu"),
            labels=labels,
            top_k=80,
        )
        if not config.validate():
            raise RuntimeError("歌声检测模型配置无效")
        return runtime.AudioTagging(config)

    @cached_property
    def _speaker(self):
        model = self._model(SPEAKER_MODEL)
        runtime = self._runtime
        config = runtime.SpeakerEmbeddingExtractorConfig(model=model, num_threads=1, provider="cpu")
        if not config.validate():
            raise RuntimeError("主播声纹模型配置无效")
        return runtime.SpeakerEmbeddingExtractor(config)

    @cached_property
    def _recognizer(self):
        model, tokens = self._model(ASR_MODEL), self._model(ASR_TOKENS)
        return self._runtime.OfflineRecognizer.from_sense_voice(
            model=model, tokens=tokens, provider="cpu", num_threads=2, language="auto",
        )

    def classify_pcm(self, pcm: bytes) -> AudioScores:
        """Score a short mono 16 kHz s16le PCM window independently."""
        if not SAMPLE_RATE * 2 <= len(pcm) <= WINDOW_BYTES:
            raise ValueError("歌声检测窗口须为 1 至 4 秒的单声道 16 kHz PCM")
        samples = pcm16_samples(pcm)
        with self._tagger_lock:
            tagger = self._tagger
            stream = tagger.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            scores = {event.name: float(event.prob) for event in tagger.compute(stream)}
        singing = max(scores.get("Singing", 0.0), scores.get("A capella", 0.0))
        speech = max(scores.get(name, 0.0) for name in ("Speech", "Conversation", "Narration, monologue"))
        return AudioScores(singing, scores.get("Music", 0.0), speech)

    def _decode(self, media: Path, start: float, end: float) -> bytes:
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= start + MAX_SONG_SECONDS):
            raise ValueError("歌切音频时间范围无效或超过 15 分钟")
        if not Path(media).is_file():
            raise ValueError("找不到歌切所用的本地音频或视频")
        command = [
            self.ffmpeg_path, "-hide_banner", "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
            "-ss", f"{start:.6f}", "-i", str(Path(media).resolve()), "-t", f"{end-start:.6f}",
            "-map", "0:a:0", "-vn", "-af", "aresample=16000:async=1:first_pts=0",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1",
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("FFmpeg 无法读取歌切音频") from exc
        if completed.returncode or len(completed.stdout) < SAMPLE_RATE * 2:
            raise RuntimeError("FFmpeg 未能解码出可核对的歌切音频")
        return completed.stdout

    def _embedding(self, pcm: bytes) -> tuple[float, ...]:
        samples = pcm16_samples(pcm)
        with self._speaker_lock:
            speaker = self._speaker
            stream = speaker.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            stream.input_finished()
            if not speaker.is_ready(stream):
                return ()
            vector = tuple(speaker.compute(stream))
        norm = math.sqrt(sum(value * value for value in vector))
        return tuple(value / norm for value in vector) if norm > 0 else ()

    def reference_embedding(self, media: Path, start: float, end: float) -> tuple[float, ...]:
        if not 8 <= end - start <= 60:
            raise ValueError("主播声纹参考需要 8 至 60 秒本人独唱")
        pcm = self._decode(media, start, end)
        candidates = [
            pcm[offset:offset + WINDOW_BYTES]
            for offset in range(0, len(pcm) - WINDOW_BYTES + 1, WINDOW_BYTES)
        ]
        windows = []
        for chunk in candidates:
            score = self.classify_pcm(chunk)
            if score.clear_singing and score.singing >= score.music * 0.45:
                vector = self._embedding(chunk)
                if vector:
                    windows.append(vector)
        if len(windows) < 2:
            return ()
        similarity = median(
            sum(a * b for a, b in zip(first, second, strict=False))
            for index, first in enumerate(windows)
            for second in windows[index + 1:]
        )
        if similarity < 0.46:
            return ()
        center = tuple(sum(column) / len(windows) for column in zip(*windows, strict=False))
        norm = math.sqrt(sum(value * value for value in center))
        return tuple(value / norm for value in center) if norm > 0 else ()

    def _recognize(self, pcm: bytes, start: float) -> list[dict[str, object]]:
        chunk_bytes = SAMPLE_RATE * 12 * 2
        margin = SAMPLE_RATE * 2 * 2
        cues = []
        for index in range(0, len(pcm), chunk_bytes):
            left = max(index - margin, 0)
            right = min(index + chunk_bytes + margin, len(pcm))
            chunk = pcm[left:right]
            if len(chunk) < SAMPLE_RATE * 2:
                break
            samples = pcm16_samples(chunk)
            with self._recognizer_lock:
                recognizer = self._recognizer
                stream = recognizer.create_stream()
                stream.accept_waveform(SAMPLE_RATE, samples)
                recognizer.decode_stream(stream)
                result = stream.result
                pieces, timestamps = result.tokens, result.timestamps
            chunk_start = start + index / (SAMPLE_RATE * 2)
            chunk_end = start + min(index + chunk_bytes, len(pcm)) / (SAMPLE_RATE * 2)
            tokens, times = _timed_tokens(
                pieces, timestamps, start + left / (SAMPLE_RATE * 2), start + right / (SAMPLE_RATE * 2),
            )
            # Overlap lets the model hear both sides of a phrase at the boundary.
            # Keep each token in the central window that owns its timestamp.
            central = [(token, time) for token, time in zip(tokens, times, strict=False) if chunk_start <= time < chunk_end]
            if central:
                cues.append({
                    "start": chunk_start, "end": chunk_end, "text": " ".join(token for token, _ in central),
                    "_token_times": tuple(time for _, time in central),
                })
        return cues

    def verify(
        self, media: Path, start: float, end: float, reference: tuple[float, ...], lyrics: str,
        *, singing: dict[float, float],
        transcript: Iterable[Mapping[str, object]] | None = None,
    ) -> SongVerification:
        if not reference:
            return SongVerification(False, "当前直播间未设置主播声纹参考")
        windows = [at for at in singing if start <= at and at + WINDOW_SECONDS <= end]
        if len(windows) < 3:
            return SongVerification(False, "清晰独唱片段不足，可能有聊天或伴唱干扰")
        try:
            pcm = self._decode(Path(media), start, end)
            end = min(end, start + len(pcm) / (SAMPLE_RATE * 2))
            similarities = {}

            def compare(points):
                values = []
                for at in sorted(points, key=singing.get, reverse=True)[:3]:
                    if at not in similarities:
                        offset = round((at - start) * SAMPLE_RATE) * 2
                        chunk = pcm[offset:offset + WINDOW_BYTES]
                        vector = self._embedding(chunk) if len(chunk) == WINDOW_BYTES else ()
                        similarities[at] = sum(a*b for a, b in zip(vector, reference, strict=True)) if vector else 0.
                    values.append(similarities[at])
                return median(values) if values else 0.

            # Check the singer even when fingerprinting fails, before spending time on ASR.
            parts = [compare(windows[len(windows)*i//3:len(windows)*(i+1)//3]) for i in range(3)]
            if max(parts) < .35:
                return SongVerification(False, "三段声纹均与样本差异较大，可能是播放原唱或他人演唱", median(parts))
            if not _lrc_lines(lyrics):
                note = "多段声音接近主播样本" if min(parts) >= .50 and median(parts) >= .58 else "未确认是主播本人"
                return SongVerification(False, note + "，缺少可核验的时间轴歌词", median(parts))
            matched = match_lyrics(lyrics, transcript if transcript is not None else self._recognize(pcm, start), start, end)
            if transcript is not None and not matched.complete:
                # Existing talk transcripts can intentionally omit music segments.
                matched = match_lyrics(lyrics, self._recognize(pcm, start), start, end)
        except (ValueError, RuntimeError) as exc:
            return SongVerification(False, str(exc))
        coverage = matched.coverage
        if not matched.complete:
            return SongVerification(False, f"歌词覆盖 {coverage:.0%}，首尾或主要段落未通过完整性核验", lyric_coverage=coverage)
        first, last = min(matched.sections[0]), max(matched.sections[-1])
        if (sum(at + WINDOW_SECONDS < first - 24 for at in windows) >= 2
                or sum(at > last + 24 for at in windows) >= 2):
            return SongVerification(False, "匹配的歌词前后还有其他歌声，请核对是否连唱", lyric_coverage=coverage)

        # Pick independent high-confidence singing windows close to matched lyrics across the song.
        section_scores = []
        used_windows = set()
        for times in matched.sections:
            selected = [at for at in windows if at not in used_windows and any(at <= t < at + WINDOW_SECONDS for t in times)]
            section_scores.append(compare(selected))
            used_windows.update(selected)
        score = median(section_scores)
        if min(section_scores) < 0.50 or score < 0.58:
            return SongVerification(False, "多个演唱段落未能确认是主播本人", score, coverage)
        return SongVerification(True, f"主播声纹三段均通过，歌词覆盖 {coverage:.0%}", score, coverage)
