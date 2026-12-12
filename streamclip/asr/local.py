"""Offline recording ASR. Only explicit deployment can access the network."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any
import wave

from song_audio import SAMPLE_RATE, pcm16_samples
from streamclip.asr.audio import infer_text_language
from streamclip.common import _sha256_file, runtime_root
from streamclip.config import LOCAL_ASR_MODEL
from tools.prepare_song_models import prepare_song_models


_ASR = "paraformer.int8.onnx"
_TOKENS = "paraformer.tokens.txt"
_PUNCT = "ct-punct.int8.onnx"
_VAD = "silero_vad.onnx"
_PARAFORMER = "sherpa-onnx-paraformer-zh-2023-09-14"
_CT_PUNCT = "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8"
_ASR_PACKAGE = (
    f"asr-models/{_PARAFORMER}.tar.bz2", 234051698,
    "9c49fd9c6fb63de8e18c1054cf3d100f804741b7e608e187923cd8ff09fa9f03",
    ((f"{_PARAFORMER}/model.int8.onnx", _ASR), (f"{_PARAFORMER}/tokens.txt", _TOKENS)),
)
_PUNCT_PACKAGE = (
    f"punctuation-models/{_CT_PUNCT}.tar.bz2", 64717756,
    "c0d5aa5f8eeb686032345e180bedf39319dc2e0556781c6264bcadba8328a6e1",
    ((f"{_CT_PUNCT}/model.int8.onnx", _PUNCT),),
)
_VAD_PACKAGE = (
    f"asr-models/{_VAD}", 643854, "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
    (("", _VAD),),
)
_FILES = {
    _ASR: (243371218, "f36a0433bcf096bd6d6f11b80a3ac8bed110bdca632fe0d731df8d1a84475945"),
    _TOKENS: (75756, "59aba8873a2ed1e122c25fee421e25f283b63290efbde85c1f01a853d83cb6e6"),
    _PUNCT: (75519198, "65a3fb9f5ad7bfb96bf69e0dc4481df97f6ee60513c1d94ce981ba6effd524b1"),
    _VAD: (_VAD_PACKAGE[1], _VAD_PACKAGE[2]),
}
# Parallel recordings and the settings self-test must not load multiple ASR sessions.
_INFERENCE = Lock()


@contextmanager
def inference_slot(progress: Callable[[str], None]) -> Iterator[None]:
    # progress also checks task cancellation while a long recording holds the model.
    while not _INFERENCE.acquire(timeout=1):
        progress("等待上一个本地识别任务完成…")
    try:
        yield
    finally:
        _INFERENCE.release()


def _model_dir() -> Path:
    return runtime_root() / "tools" / "song-models"


def _valid(name: str, verify: bool) -> bool:
    path = _model_dir() / name
    size, digest = _FILES[name]
    try:
        return (path.is_file() and path.stat().st_size == size
                and (not verify or _sha256_file(path) == digest))
    except OSError:
        return False


def local_asr_installed(*, verify: bool = False) -> bool:
    # Window creation only checks sizes. Always verify hashes before native loading.
    return all(_valid(name, verify) for name in _FILES)


def _load_models():
    try:
        import sherpa_onnx
    except (OSError, ImportError) as exc:
        raise RuntimeError("无法加载本地语音运行库，请修复程序或按 requirements.txt 安装依赖。") from exc
    if not local_asr_installed(verify=True):
        raise RuntimeError("本地语音模型缺失或校验失败，请在“语音与 AI”中一键部署或修复。")
    root = _model_dir()
    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = str(root / _VAD)
    config.silero_vad.threshold = 0.4
    config.silero_vad.min_speech_duration = 0.18
    config.silero_vad.min_silence_duration = 0.55
    config.silero_vad.max_speech_duration = 18
    if not config.validate():
        raise RuntimeError("本地语音检测模型配置无效。")
    vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=45)
    recognizer = sherpa_onnx.OfflineRecognizer.from_paraformer(
        paraformer=str(root / _ASR), tokens=str(root / _TOKENS), num_threads=2, provider="cpu",
    )
    return vad, recognizer


def _punctuator():
    import sherpa_onnx

    model = sherpa_onnx.OfflinePunctuationModelConfig(ct_transformer=str(_model_dir() / _PUNCT))
    return sherpa_onnx.OfflinePunctuation(sherpa_onnx.OfflinePunctuationConfig(model))


def deploy_local_asr(progress: Callable[[str], None]) -> None:
    progress("正在校验本地模型…")
    packages = tuple(
        package for package in (_ASR_PACKAGE, _PUNCT_PACKAGE, _VAD_PACKAGE)
        if not all(_valid(name, True) for _, name in package[3])
    )
    if packages:
        def report(message: str) -> None:
            progress(message.replace(Path(_ASR_PACKAGE[0]).name, LOCAL_ASR_MODEL)
                     .replace(Path(_PUNCT_PACKAGE[0]).name, "标点模型").replace(_VAD, "Silero VAD"))

        with TemporaryDirectory(prefix="streamclip-asr-") as cache:
            prepare_song_models(_model_dir(), Path(cache), report, packages=packages)
    progress("正在等待测试本地语音识别…")
    with inference_slot(progress):
        vad, recognizer = _load_models()
        vad.accept_waveform([0.0] * vad.config.silero_vad.window_size)
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, [0.0] * SAMPLE_RATE)
        recognizer.decode_stream(stream)
        del stream, recognizer, vad
        if "你好" not in _punctuator().add_punctuation("你好"):
            raise RuntimeError("本地标点模型自检失败，请校验并修复模型。")


def _speech_ranges(audio, vad, progress):
    """Feed exactly one VAD frame at a time. All offsets refer to the input WAV."""
    total = audio.getnframes()
    window = vad.config.silero_vad.window_size
    last_end = active = next_report = 0
    while audio.tell() < total:
        pcm = audio.readframes(window)
        if not pcm:
            raise RuntimeError("本地转写音频不完整，请重新提取。")
        pos = audio.tell()
        vad.accept_waveform(pcm16_samples(pcm.ljust(2 * window, b"\0")))
        active = active + window if vad.is_speech_detected() else 0
        # Silero's max duration only encourages a break. Bound the decoder's
        # working set even when continuous speech contains no pauses.
        if active >= SAMPLE_RATE * 23 or pos == total:
            vad.flush()
            active = 0
        while not vad.empty():
            segment = vad.front
            # Keep quiet consonants at both edges without decoding a sample twice.
            start = max(last_end, segment.start - SAMPLE_RATE // 4)
            end = min(total, segment.start + len(segment.samples) + SAMPLE_RATE // 8)
            vad.pop()
            if end > start:
                yield start, end
                audio.setpos(pos)
                last_end = end
        if pos >= next_report or pos == total:
            progress(f"本地识别 · {LOCAL_ASR_MODEL} {pos * 100 // total}%")
            next_report = pos + 20 * SAMPLE_RATE


def _utterance(result, offset: float, end: float) -> dict[str, Any] | None:
    text = result.text.strip()
    if not any(char.isalnum() for char in text):
        return None
    item = {
        "start": round(offset, 3), "end": round(end, 3), "text": text,
        "language": infer_text_language(text), "audio_type": "speech",
    }
    tokens, times = result.tokens, result.timestamps
    if len(tokens) == len(times):
        # Paraformer emits English word pieces such as ye@@ ster@@ day.
        # Preserve the first onset and estimate the end from the last piece.
        words = []
        prefix = ""
        for i, token in enumerate(tokens):
            if not prefix:
                left = round(offset + times[i], 3)
            token = prefix + token.strip()
            if token.endswith("@@"):
                prefix = token[:-2]
                continue
            prefix = ""
            if not any(char.isalnum() for char in token):
                continue
            right = min(end, offset + times[i] + 0.6, offset + times[i + 1] if i + 1 < len(times) else end)
            if round(right, 3) <= left or left < offset - 0.001 or (words and left < words[-1]["end"]):
                break
            words.append({"start": left, "end": round(right, 3), "text": token})
        else:
            if words and not prefix:
                item.update(words=words, start=words[0]["start"], end=words[-1]["end"])
    return item


def transcribe_local(path: Path, progress: Callable[[str], None], duration: float | None) -> list[dict[str, Any]]:
    with inference_slot(progress):
        progress(f"正在加载本地 {LOCAL_ASR_MODEL}…")
        # Return from the decoder before allocating the punctuation session.
        segments = _recognize(path, progress, duration)
        progress("正在恢复本地字幕标点…")
        punctuator = _punctuator()
        for i, item in enumerate(segments):
            if i and i % 100 == 0:
                progress(f"恢复标点 {i}/{len(segments)}")
            text = item["text"]
            punctuated = punctuator.add_punctuation(text)
            if "".join(filter(str.isalnum, punctuated)) == "".join(filter(str.isalnum, text)):
                item["text"] = punctuated
        return segments


def _recognize(path: Path, progress: Callable[[str], None], duration: float | None) -> list[dict[str, Any]]:
    with wave.open(str(path), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise ValueError("本地识别需要 16 kHz 单声道 PCM16 WAV 音频。")
        vad, recognizer = _load_models()
        segments = []
        for start, stop in _speech_ranges(audio, vad, progress):
            offset, end = start / SAMPLE_RATE, stop / SAMPLE_RATE
            if duration and duration > 0:
                end = min(end, duration)
            if end <= offset:
                break
            audio.setpos(start)
            samples = pcm16_samples(audio.readframes(stop - start))
            stream = recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            recognizer.decode_stream(stream)
            item = _utterance(stream.result, offset, end)
            if item:
                segments.append(item)
    if not segments:
        raise RuntimeError("本地未识别到有效语音，请检查音轨。")
    return segments
