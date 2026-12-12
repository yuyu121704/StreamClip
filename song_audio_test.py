"""Song verification regression checks. Pass an upstream sample root for a model smoke test."""
import argparse
import tempfile
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor
from math import sqrt
from pathlib import Path

from song_audio import SongAudioAnalyzer, WINDOW_BYTES, _timed_tokens, match_lyrics
from song_workflow import SongSpans


def check_lyrics():
    lines = [
        "清晨窗外细雨无声", "翻过群山一路向北", "沿着心事穿过街巷", "岩石迎着潮起潮落",
        "远方有人守着灯火", "雪花唤醒迷途旅者", "光阴慢慢吹散昨日", "等待春风落在掌心",
        "城外渡口无人端坐", "牧童牵着水牛经过", "河流绕过浅色山丘", "海鸥衔来几朵白云",
        "初霁天空还有浮影", "无边原野放飞想念", "闪电照亮遥远时钟", "暮色倾听空中回响",
        "我们一起等待星光", "梦里归处留着木门",
    ]
    order = list(range(12)) + [4, 5, 6, 7] + list(range(12, 18))
    stamps = [8 + index * 4 for index in range(len(order))]
    lrc = "\n".join(f"[{time // 60:02d}:{time % 60:02d}.00]{lines[index]}" for time, index in zip(stamps, order, strict=False))
    cues = [{"start": time + 150, "end": time + 153, "text": lines[index]} for time, index in zip(stamps, order, strict=False)]

    assert match_lyrics(lrc, cues, 150, 250).complete
    without_repeat = cues[:12] + [
        {**cue, "start": cue["start"] - 16, "end": cue["end"] - 16} for cue in cues[16:]
    ]
    assert match_lyrics(lrc, without_repeat, 150, 250).complete

    missing_verse = match_lyrics(lrc, cues[:8] + cues[12:], 150, 250)
    assert missing_verse.coverage >= 0.72
    assert not missing_verse.complete
    missing_across_sections = match_lyrics(lrc, cues[:10] + cues[12:16] + cues[18:], 150, 250)
    assert missing_across_sections.coverage >= 0.72
    assert not missing_across_sections.complete
    assert not match_lyrics(lrc, cues[4:8] * 3, 150, 250).complete
    assert not match_lyrics(lrc, cues[:-2], 150, 250).complete
    assert not match_lyrics(lrc, cues, 0, 150).complete
    assert _timed_tokens(["天", "空", " a", "gain"], [1.0, 2.0, 2.5, 3.5], 10, 14) == (
        ("天", "空", "again"), (11, 12, 13.5),
    )


def check_models(sample_root: Path, ffmpeg: str):
    analyzer = SongAudioAnalyzer(Path(__file__).resolve().parent / "tools" / "song-models", ffmpeg)
    analyzer.check_ready(verify=True)
    tagging = sample_root / "sherpa-onnx-ced-mini-audio-tagging-2024-04-19" / "test_wavs"
    positive = analyzer._decode(tagging / "3.wav", 0, 8)
    negative = analyzer._decode(tagging / "2.wav", 0, 8)
    asr = sample_root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17" / "test_wavs"
    speech = analyzer._decode(asr / "zh.wav", 0, 8)
    other_speech = analyzer._decode(asr / "en.wav", 0, 4)

    def analyze(window):
        score = analyzer.classify_pcm(window).singing
        recognized = analyzer._recognize(speech, 120)
        embedding = analyzer._embedding(speech[:WINDOW_BYTES])
        other = analyzer._embedding(other_speech)
        assert "开饭时间" in recognized[0]["text"].replace(" ", "")
        assert all(120 <= timestamp <= 128 for timestamp in recognized[0]["_token_times"])
        assert len(embedding) == len(other) == 192
        assert sum(a * b for a, b in zip(embedding, other, strict=False)) < 0.50
        return score

    with ThreadPoolExecutor(max_workers=3) as workers:
        first, second, opposing = workers.map(
            analyze, (positive[:WINDOW_BYTES], positive[WINDOW_BYTES:], negative[:WINDOW_BYTES]),
        )
    assert first >= 0.30 and second >= 0.30 and opposing < 0.17

    # Exercise the real mixed signal, including speech louder than the underlying vocal.
    def normalized(pcm):
        samples = array("h", pcm)
        rms = sqrt(sum(x*x for x in samples) / len(samples))
        return [x/rms for x in samples]

    spoken = normalized((speech*2)[:len(positive)])
    sung = normalized(positive)
    mixed = array("h", (max(-32768, min(32767, round(1500*(s + .5*t))))
                        for s, t in zip(sung, spoken, strict=True))).tobytes()
    spans = SongSpans()
    for i, raw in enumerate((mixed[:WINDOW_BYTES], mixed[WINDOW_BYTES:])):
        scores = analyzer.classify_pcm(raw)
        assert not scores.clear_singing
        spans.push(i*4, i*4+4, scores)
    assert spans.finish() is None
    reference = analyzer.reference_embedding(tagging / "3.wav", 0, 8)
    assert len(reference) == 192 and not analyzer.reference_embedding(tagging / "2.wav", 0, 8)
    with tempfile.TemporaryDirectory(prefix="streamclip-singer-") as folder:
        sample = Path(folder) / "song.wav"
        with wave.open(str(sample), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(positive * 10)
        strengths = {at: (second if at % 8 else first) for at in range(0, 32, 4)}
        local = analyzer.verify(sample, 0, 32, reference, "", singing=strengths)
        assert not local.confirmed and local.speaker_score > .58 and "接近" in local.reason
        other = analyzer.verify(sample, 0, 32, analyzer._embedding(speech[:WINDOW_BYTES]), "", singing=strengths)
        assert not other.confirmed and "他人演唱" in other.reason
        # Synthetic text pairs test alignment and section selection, not real sung-word ASR accuracy.
        cues = [{"start": i*4, "end": i*4+3, "text": f"line{i} verse{i}"} for i in range(8)]
        lrc = "\n".join(f"[00:{cue['start']:02d}]{cue['text']}" for cue in cues)
        matched = analyzer.verify(sample, 0, 32, reference, lrc, singing=strengths, transcript=cues)
        assert matched.confirmed and matched.lyric_coverage == 1
        extra = analyzer.verify(sample, 0, 80, reference, lrc, singing={**strengths, 64: first, 68: second}, transcript=cues)
        assert not extra.confirmed and "连唱" in extra.reason
        gap = {t: score for t, score in strengths.items() if not 8 <= t < 24}
        assert not analyzer.verify(sample, 0, 32, reference, lrc, singing=gap, transcript=cues).confirmed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples-dir", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    args = parser.parse_args()
    check_lyrics()
    if args.samples_dir:
        check_models(args.samples_dir, args.ffmpeg)
    print("歌切音频检查通过")
