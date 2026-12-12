import subprocess
from unittest.mock import patch

import av
import pytest

import app


@pytest.mark.media
def test_probe_and_smart_cut(tmp_path):
    renderer = app.FFmpeg(app.Settings(base_dir=str(tmp_path), media_profile="balanced"))
    renderer.ensure_tools()
    source = tmp_path / "原始录播.mp4"
    target = tmp_path / "粗切.mp4"
    subprocess.run([
        renderer.settings.ffmpeg_path, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=s=320x180:r=30:d=18", "-f", "lavfi", "-i", "sine=r=48000:d=18",
        "-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-sc_threshold", "0", "-c:a", "aac", source,
    ], check=True, timeout=40)
    with patch.object(renderer, "_run", side_effect=AssertionError("unexpected subprocess")):
        assert renderer.duration(source) == 18 and renderer.has_video(source)
    with patch.object(av, "open", side_effect=av.FFmpegError(22, "invalid")):
        assert renderer.duration(source) == 18 and renderer.has_video(source)

    with patch.object(renderer, "_run", wraps=renderer._run) as calls:
        renderer.clip(source, target, 1.3, 15.3)
    assert any("h264_mp4toannexb" in c.args[0] for c in calls.call_args_list)
    assert not any("libx264" in c.args[0] and "-frames:v" not in c.args[0] for c in calls.call_args_list)

    def pixels(path):
        with av.open(str(path)) as media:
            assert len(media.streams.audio) == 1
            return [f.to_image(width=64, height=36).convert("L").tobytes() for f in media.decode(video=0)]

    original = pixels(source)[39:459]
    result = pixels(target)
    assert len(result) == len(original) == 420
    assert result[21:381] == original[21:381]
    for i in (0, 20, 381, 419):
        assert sum(abs(a - b) for a, b in zip(original[i], result[i], strict=True)) < 64 * 36 * 3
    with pytest.raises(RuntimeError, match="帧数"):
        renderer.validate_media(target, 14, audio=True, expected_frames=419)

    original_validate = renderer.validate_media

    def reject_copy(*args, **kwargs):
        if "expected_frames" in kwargs:
            raise RuntimeError("invalid join")
        original_validate(*args, **kwargs)

    with patch.object(renderer, "validate_media", side_effect=reject_copy) as validate:
        renderer.clip(source, target, 1.3, 15.3)
        assert validate.call_count == 2
    renderer.validate_media(target, 14, audio=True, decode=True)
    assert not list(tmp_path.glob(".clip-*"))
    with patch.object(renderer, "_smart_clip", side_effect=AssertionError("subtitles require filtering")):
        srt = tmp_path / "test.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nTest\n", encoding="utf-8")
        renderer.clip(source, target, 1.3, 15.3, srt)


@pytest.mark.unit
def test_profile_invalidates_render_and_uses_tuned_nvenc():
    settings = app.Settings()
    before = app.clip_render_signature(settings)
    settings.media_profile = "fast"
    assert app.clip_render_signature(settings) != before
    options = app.FFmpeg._clip_encoders["h264_nvenc"]
    assert options[options.index("-cq") + 1] == "29"
