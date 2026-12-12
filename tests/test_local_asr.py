"""Offline ASR regressions. Real speech uses the upstream test_wavs/zh.wav."""
import json
import os
import shutil
from types import SimpleNamespace
from unittest.mock import patch
import wave

import pytest

import app
from quick_forms import settings_values, validated_settings
from streamclip.asr import local, moss_models


@pytest.mark.unit
def test_local_asr_timestamps():
    result = SimpleNamespace(text="你好，StreamClip！", tokens=["你", "好", "，", "Stream@@", "Clip", "！"],
                             timestamps=[0.12, 0.36, 0.6, 1.1, 1.4, 2.7])
    item = local._utterance(result, 60.0, 63.0)
    assert item["text"] == result.text and item["audio_type"] == "speech"
    assert item["words"][-1] == {"text": "StreamClip", "start": 61.1, "end": 62.0}
    assert item["start"] == 60.12 and item["end"] == 62.0
    srt = app.build_clip_srt([item], 60, 63)
    assert "00:00:00,120 --> 00:00:00,600" in srt and "00:00:01,100 --> 00:00:02,000" in srt
    result.timestamps = []
    assert "words" not in local._utterance(result, 60, 63)


@pytest.mark.unit
def test_old_song_model_does_not_count_as_local_asr(tmp_path, monkeypatch):
    monkeypatch.setattr(local, "_model_dir", lambda: tmp_path)
    for name in ("sensevoice.int8.onnx", "sensevoice.tokens.txt"):
        (tmp_path / name).write_bytes(b"keep")
    assert not local.local_asr_installed()
    with (
        patch.object(local, "prepare_song_models", side_effect=RuntimeError("offline")) as prepare,
        pytest.raises(RuntimeError, match="offline"),
    ):
        local.deploy_local_asr(lambda _: None)
    packages = prepare.call_args.kwargs["packages"]
    assert {dst for package in packages for _, dst in package[3]} == {
        "paraformer.int8.onnx", "paraformer.tokens.txt", "ct-punct.int8.onnx", "silero_vad.onnx",
    }


@pytest.mark.integration
@pytest.mark.parametrize("provider", ["local", "moss"])
def test_local_asr_never_falls_back(tmp_path, monkeypatch, provider):
    monkeypatch.setattr(local, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(moss_models, "moss_asr_installed", lambda: False)
    settings = app.Settings(base_dir=str(tmp_path), dashscope_api_key="offline-test", auto_slice=False)
    config = tmp_path / "settings.json"
    values = dict(settings_values(settings), transcription_provider=provider, dashscope_api_key="", dashscope_model="")
    with patch(f"quick_forms.{provider}_asr_installed", return_value=False), pytest.raises(ValueError, match="部署"):
        validated_settings(settings, values, (), [], "", [])
    with patch(f"quick_forms.{provider}_asr_installed", return_value=True) as check:
        validated_settings(settings, values, (), [], "", []).save(config)
        check.assert_called_once_with(verify=True)
    settings = app.Settings.load(config)
    assert settings.transcription_provider == provider and settings.dashscope_api_key == "offline-test"
    media = tmp_path / "test.mp4"
    media.write_bytes(b"offline")
    old = media.with_suffix(".transcript.json")
    old.write_bytes(b"keep previous transcript")
    db = app.Database(tmp_path / "app.db")
    service = app.RecorderService(settings, db, app.queue.Queue())
    try:
        rid = db.create_recording("1", "offline", "test", str(media), app.now_text())
        db.finish_recording(rid, "complete", str(media), app.now_text(), 5)
        with patch.object(service, "_schedule_task"):
            task = service.analyze_recording(rid)
        settings.transcription_provider = "dashscope"
        with patch.object(app.DashScopeTranscriber, "transcribe") as cloud, patch("tools.prepare_song_models.urlopen") as download:
            service._analyze_recording(rid, task)
            assert "本地语音模型" in db.get_task(task)["error"]
            assert ("MOSS" in db.get_task(task)["error"]) == (provider == "moss")
            assert old.read_bytes() == b"keep previous transcript"
            cloud.assert_not_called()
            download.assert_not_called()
    finally:
        service.stop()
        db.close()


@pytest.mark.unit
def test_moss_dispatch_and_failure(tmp_path):
    settings = app.Settings(base_dir=str(tmp_path), transcription_provider="moss")
    recognizer = app.Transcriber(settings)
    audio = tmp_path / "talk.wav"
    segments = [{"text": "你好", "start": 0.5, "end": 1.0, "speaker_id": "1"}]
    with (
        patch("streamclip.asr.moss.transcribe_moss", return_value=segments) as moss,
        patch.object(app.DashScopeTranscriber, "transcribe") as cloud,
        patch.object(local, "transcribe_local") as paraformer,
    ):
        assert recognizer.transcribe(audio, print, 3) == segments
        moss.assert_called_once_with(audio, print, 3)
        assert recognizer.last_metadata["provider"] == "moss"
        assert recognizer.last_metadata["model"] == "MOSS 0.9B Q5"
        assert recognizer.last_metadata["diarization_enabled"]
        moss.side_effect = RuntimeError("识别失败")
        with pytest.raises(RuntimeError, match="识别失败"):
            recognizer.transcribe(audio, print, 3)
        cloud.assert_not_called()
        paraformer.assert_not_called()


@pytest.mark.media
@pytest.mark.skipif(not os.getenv("LIVECLIP_TEST_ASR_WAV"), reason="Set LIVECLIP_TEST_ASR_WAV to SenseVoice test_wavs/zh.wav")
def test_local_asr_recording(tmp_path):
    with wave.open(os.environ["LIVECLIP_TEST_ASR_WAV"], "rb") as source:
        pcm = source.readframes(source.getnframes())
    media = tmp_path / "talk.wav"
    with wave.open(str(media), "wb") as target:
        target.setparams((1, 2, 16000, 0, "NONE", ""))
        target.writeframes(bytes(3 * 32000) + pcm + bytes(21 * 32000) + pcm)
    settings = app.Settings(base_dir=str(tmp_path), transcription_provider="local", auto_slice=False,
                            ffmpeg_path=os.getenv("LIVECLIP_TEST_FFMPEG", "ffmpeg"))
    db = app.Database(tmp_path / "app.db")
    service = app.RecorderService(settings, db, app.queue.Queue())
    try:
        rid = db.create_recording("1", "offline", "test", str(media), app.now_text())
        db.finish_recording(rid, "complete", str(media), app.now_text(), 24 + 2 * len(pcm) / 32000)
        with patch("tools.prepare_song_models.urlopen") as download, patch.object(app.DashScopeTranscriber, "transcribe") as cloud:
            local.deploy_local_asr(lambda _: None)
            service._analyze_recording(rid)
            cloud.assert_not_called()
            download.assert_not_called()
        saved = app.load_verified_transcript(media, media.with_suffix(".transcript.json"))
        first, second = saved["segments"]
        assert all("开放时间" in item["text"] and item["text"].endswith("。")
                   and item["language"] == "zh" and item["words"] for item in (first, second))
        assert 3 < first["start"] < 4 and abs(second["start"] - first["start"] - 21 - len(pcm) / 32000) < 0.25
        assert "时间" in media.with_suffix(".transcript.srt").read_text(encoding="utf-8")
        assert saved["provider"] == "local" and saved["asr_metadata"]["glossary_hotword_count"] == 0
        assert json.loads(db.get_recording(rid)["metadata_json"])["model"] == "Paraformer-Large INT8"
    finally:
        service.stop()
        db.close()


@pytest.mark.media
@pytest.mark.skipif(not os.getenv("LIVECLIP_TEST_ASR_WAV"), reason="Set LIVECLIP_TEST_ASR_WAV to SenseVoice test_wavs/zh.wav")
def test_installed_moss_recording(tmp_path):
    if not moss_models.moss_asr_installed():
        pytest.skip("Requires installed MOSS runtime and weights")
    media = tmp_path / "talk.wav"
    shutil.copyfile(os.environ["LIVECLIP_TEST_ASR_WAV"], media)
    pending = [media.with_suffix(s) for s in (".asr.wav", ".asr.wav.timeline.json", ".asr.upload.mp3.dashscope-task.json")]
    for file in pending:
        file.write_bytes(b"pending cloud task")
    with wave.open(str(media), "rb") as source:
        duration = source.getnframes() / source.getframerate()
    settings = app.Settings(base_dir=str(tmp_path), transcription_provider="moss", auto_slice=False,
                            ffmpeg_path=os.getenv("LIVECLIP_TEST_FFMPEG", "ffmpeg"))
    db = app.Database(tmp_path / "app.db")
    service = app.RecorderService(settings, db, app.queue.Queue())
    try:
        rid = db.create_recording("1", "offline", "test", str(media), app.now_text())
        db.finish_recording(rid, "complete", str(media), app.now_text(), duration)
        with patch.object(service, "_schedule_task"):
            task = service.analyze_recording(rid)
        settings.transcription_provider = "dashscope"
        with (
            patch("tools.prepare_song_models.urlopen", side_effect=AssertionError("unexpected download")) as download,
            patch.object(app.DashScopeTranscriber, "transcribe") as cloud,
            patch("app.analyze_transcript", return_value=("离线验证", [])),
        ):
            moss_models.deploy_moss_asr(lambda _: None)
            service._analyze_recording(rid, task)
            download.assert_not_called()
            cloud.assert_not_called()
        assert db.get_task(task)["status"] == "complete", db.get_task(task)["error"]
        saved = app.load_verified_transcript(media, media.with_suffix(".transcript.json"))
        assert saved["provider"] == "moss" and saved["asr_metadata"]["speakers"]
        assert all(file.read_bytes() == b"pending cloud task" for file in pending)
        assert not list(tmp_path.glob("talk.local.asr.wav*"))
        assert all(0 <= row["start"] < row["end"] <= duration for row in saved["segments"])
        assert "-->" in media.with_suffix(".transcript.srt").read_text(encoding="utf-8")
    finally:
        service.stop()
        db.close()
