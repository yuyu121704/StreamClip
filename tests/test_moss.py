"""Decoder boundaries are tested without downloading or loading the native model."""
from contextlib import nullcontext
import wave

import pytest

from streamclip.asr import local, moss


pytestmark = pytest.mark.unit


def _wav(path, pcm, rate=16000):
    with wave.open(str(path), "wb") as target:
        target.setparams((1, 2, rate, 0, "NONE", ""))
        target.writeframes(pcm)
    return path


def _turn(start, end, speaker, text):
    return {"start": start, "end": end, "speaker_id": speaker, "text": text}


def test_language_hints_keep_kanji_with_kana():
    assert moss.infer_text_language("学校でパンを買う。") == "ja"
    assert moss.infer_text_language("佢今晚唔喺度。") == "yue"
    assert moss.infer_text_language("今天一起看直播吗？") == "zh"
    assert moss.infer_text_language("같이 가요") == "ko"
    assert moss.infer_text_language("谢谢大家 Thank you") == "mixed"


def test_window_bounds_retry_and_coverage(tmp_path):
    path = _wav(tmp_path / "long.wav", b"\x01\x00" * (16000 * 46))
    calls = []

    def decode(pcm, offset):
        stop = offset + len(pcm) / 32000
        calls.append((offset, stop))
        if len(calls) == 1:
            raise moss._Shorten
        return [_turn(offset, stop, 1, "测试")]

    with wave.open(str(path), "rb") as source:
        blocks = list(moss._windows(source, source.getnframes(), decode, lambda _: None))
    assert len(blocks) == len(calls) - 1
    assert calls[0][0] == calls[1][0] == 0 and calls[0][1] > calls[1][1]
    assert calls[-1][1] == 46 and max(b - a for a, b in calls) <= 29
    for (_, stop), (left, right) in zip(calls[1:], calls[2:], strict=False):
        assert left < stop < right


def test_invalid_input_silence_and_incomplete_output(tmp_path, monkeypatch):
    path = tmp_path / "audio.wav"
    with pytest.raises(ValueError, match="16 kHz"):
        moss.transcribe_moss(_wav(path, bytes(16000), 8000), print, None)

    def truncated(pcm, offset):
        raise moss._Shorten

    monkeypatch.setattr(moss, "_decoder", lambda: nullcontext(truncated))
    with pytest.raises(RuntimeError, match="未识别到有效语音"):
        moss.transcribe_moss(_wav(path, bytes(32000)), print, None)
    _wav(path, b"\x01\x00" * 64000)
    with pytest.raises(RuntimeError, match="完整"):
        moss.transcribe_moss(path, print, None)
    with path.open("r+b") as target:
        target.truncate(800)
    with pytest.raises(RuntimeError, match="音频不完整"):
        moss.transcribe_moss(path, print, None)
    assert not local._INFERENCE.locked()


def test_cancel_while_another_recording_holds_inference(tmp_path):
    def cancelled(message):
        assert "等待" in message
        raise InterruptedError("cancelled")

    with local._INFERENCE:
        with pytest.raises(InterruptedError, match="cancelled"):
            moss.transcribe_moss(tmp_path / "not-opened.wav", cancelled, None)
        assert local._INFERENCE.locked()


def test_join_overlapping_speakers_and_continuous_speech():
    blocks = [[_turn(9, 11, 1, "你好，世界。"), _turn(10, 11.5, 2, "我在！")],
              [_turn(10, 12, 1, "世界，你好！"), _turn(10, 11.5, 2, "我在"),
               _turn(10, 12, 3, "我在！")]]
    rows = moss._join(blocks)
    assert [(r["speaker_id"], r["text"]) for r in rows] == [(1, "你好，世界，你好！"), (2, "我在！"), (3, "我在！")]
    assert rows[0]["start"] == 9 and rows[0]["end"] == 12
    tail = moss._join([[_turn(10, 13, 1, "明天就要开学了。")], [_turn(12, 13.1, 1, "又要开学了")]])
    assert tail == [_turn(10, 13.1, 1, "明天就要开学了。")]
    seam = moss._join([[_turn(0, 4, 1, "观众朋友可以举手参加。")],
                       [_turn(4, 8, 1, "那么可以举手参加，请等一下。")]])
    assert [r["text"] for r in seam] == ["观众朋友可以举手参加，请等一下。"]


def test_speaker_labels_follow_voice_across_blocks(tmp_path, monkeypatch):
    a, b = b"\x01\x00" * 32000, b"\x02\x00" * 32000
    path = _wav(tmp_path / "turns.wav", a + b + b + a)
    blocks = [[_turn(0, 2, 1, "甲"), _turn(2, 4, 2, "乙")],
              [_turn(4, 6, 1, "乙"), _turn(6, 8, 2, "甲")]]
    monkeypatch.setattr(moss.SongAudioAnalyzer, "_embedding", lambda _self, pcm: {a: (0, 1), b: (1, 0)}[pcm])
    with wave.open(str(path), "rb") as source:
        moss._link_speakers(source, blocks, lambda _: None)
    assert [r["speaker_id"] for r in moss._join(blocks)] == [1, 2, 2, 1]


def test_returning_voice_does_not_suppress_interruptions(tmp_path, monkeypatch):
    path = _wav(tmp_path / "dialogue.wav", b"\x01\x00" * 16000 * 11)
    # Even identical voice embeddings must not collapse simultaneous speakers.
    monkeypatch.setattr(moss.SongAudioAnalyzer, "_embedding", lambda _self, _pcm: (1.0, 0.0))
    blocks = [[_turn(0, 2, 1, "开场")],
              [_turn(2, 4, 1, "上半句"), _turn(4.5, 6, 3, "下半句"), _turn(5.5, 5.7, 2, "咦")],
              [_turn(6, 9, 1, "请回答"), _turn(8, 11, 2, "收到")]]
    with wave.open(str(path), "rb") as source:
        moss._link_speakers(source, blocks, lambda _: None)
    rows = moss._join(blocks)
    assert [r["speaker_id"] for r in rows[:4]] == [1, 1, 1, ""]
    assert rows[3]["text"] == "咦" and rows[4]["speaker_id"] != rows[5]["speaker_id"]


def test_split_voice_labels_before_any_profile_exists(tmp_path, monkeypatch):
    path = _wav(tmp_path / "first.wav", b"\x01\x00" * 16000 * 10)
    monkeypatch.setattr(moss.SongAudioAnalyzer, "_embedding", lambda _self, _pcm: (1.0, 0.0))
    blocks = [[_turn(0, 2, 1, "早上"), _turn(2, 5, 2, "好呀"), _turn(4, 7, 3, "你好")],
              [_turn(8, 10, 1, "再见")]]
    with wave.open(str(path), "rb") as source:
        moss._link_speakers(source, blocks, lambda _: None)
    assert [r["speaker_id"] for r in blocks[0]] == [1, 1, 2]
