import subprocess
import threading
from unittest.mock import patch

import av
import pytest
from PIL import Image

import app


@pytest.mark.media
def test_cover_frames_keep_vfr_timing_and_fallback(tmp_path):
    cancelled = threading.Event()
    renderer = app.FFmpeg(app.Settings(base_dir=str(tmp_path)), cancelled)
    renderer.ensure_tools()
    source = tmp_path / "候选画面.mp4"
    args = [renderer.settings.ffmpeg_path, "-nostdin", "-v", "error"]
    # Vary brightness by source frame number so incorrect seeks are visible in the contact sheet.
    subprocess.run([*args, "-f", "lavfi", "-i", "color=white:size=96x128:rate=25:duration=4",
                    "-vf", "geq=lum='if(lt(X,W/2),16,40+N)':cb=128:cr=128,select='if(lt(t,2),not(mod(n,3)),1)'",
                    "-fps_mode", "vfr", "-output_ts_offset", "2", "-c:v", "libx264", "-g", "16", source],
                   check=True, timeout=30)

    def review(name):
        return renderer.review_cover(source, tmp_path / name, 0, 4, {"editor_frame_time": 1.15}, lambda _: None)

    with patch.object(av, "open", wraps=av.open) as opened, patch.object(renderer, "_run", side_effect=AssertionError):
        batch = review("batch.mp4")
        assert opened.call_count == 1
    with patch.object(av, "open", side_effect=av.FFmpegError(22, "bad stream")):
        fallback = review("legacy.mp4")
    for result in (batch, fallback):
        assert result["representative_timestamp"] == 1.15
        assert result["cover_candidate_times"] == [1.15, 0.2, 1.0, 2.0, 3.0, 3.8]
        with Image.open(result["cover_candidates_path"]) as sheet:
            pixels = [sheet.getpixel((i % 2 * 640 + 380, i // 2 * 390 + 130))[0] for i in range(6)]
            assert pixels == pytest.approx([(24 + n) * 255 / 219 for n in (30, 6, 27, 50, 75, 95)], abs=4)

    rotated = tmp_path / "rotated.mp4"
    subprocess.run([*args, "-display_rotation:v:0", "90", "-i", source, "-c", "copy", rotated], check=True, timeout=30)
    assert not renderer._cover_frames(rotated, [0.2], lambda _: None)
    with pytest.raises(app.TaskCancelled):
        renderer._cover_frames(source, [0.2], lambda _: cancelled.set())
