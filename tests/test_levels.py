"""Run fast checks in parallel and keep native desktop checks in a separate process."""
from pathlib import Path
import subprocess
import sys

import pytest

import self_test as suite
from song_audio_test import check_lyrics
from song_netease_test import self_check as check_song_recognizer
from song_workflow_test import run as check_song_workflow


@pytest.mark.unit
@pytest.mark.parametrize("check", (*suite.UNIT_CHECKS, check_lyrics, check_song_recognizer), ids=lambda fn: fn.__name__)
def test_unit(check):
    check()


@pytest.mark.integration
@pytest.mark.parametrize("check", (*suite.SERVICE_CHECKS, suite.assert_qt_packaging,
                                  suite.assert_readme_uses_current_settings_labels, suite.assert_asr_model_setup,
                                  suite.assert_ai_model_setup, suite.assert_bilibili_account_setup), ids=lambda fn: fn.__name__)
def test_integration(check):
    check()


@pytest.mark.media
@pytest.mark.parametrize("check", (suite.assert_asr_media_timeline_with_ffmpeg, suite.assert_recording_media_with_ffmpeg,
                                   suite.assert_reference_rendering_with_ffmpeg), ids=lambda fn: fn.__name__)
def test_media(check, tmp_path):
    check(tmp_path)


@pytest.mark.media
def test_song_workflow():
    check_song_workflow()


@pytest.mark.ui
@pytest.mark.parametrize("script", ("quick_ui_test.py", "clip_editor_test.py"))
def test_desktop(script):
    subprocess.run([sys.executable, script], cwd=Path(suite.__file__).parent, check=True, timeout=240)
