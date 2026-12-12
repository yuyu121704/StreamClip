"""Exercise the real file checks and atomic installs without network or a native decoder."""
from hashlib import sha256
from io import BytesIO
from unittest.mock import patch

import pytest

from streamclip.asr import moss, moss_models as models
from tools import prepare_song_models as downloads


pytestmark = pytest.mark.unit


def _tiny_models(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "_model_dir", lambda: tmp_path)
    monkeypatch.setattr(models, "_supported", lambda: True)
    monkeypatch.setattr(models, "_runtime_ok", lambda verify: True)
    monkeypatch.setattr(models, "_SIZE", 4)
    monkeypatch.setattr(models, "_HASH", sha256(b"moss").hexdigest())
    asset, _, _, files = models.CAMPPLUS_PACKAGE
    monkeypatch.setattr(models, "CAMPPLUS_PACKAGE", (asset, 4, sha256(b"cam+").hexdigest(), files))
    return models.model_path(), tmp_path / files[0][1]


def test_repair_invalid_weights_then_reuse_offline(tmp_path, monkeypatch):
    weights, speaker = _tiny_models(tmp_path, monkeypatch)
    weights.write_bytes(b"old!")
    speaker.write_bytes(b"bad!")
    assert not models.moss_asr_installed(verify=True)

    with (
        patch.object(downloads, "urlopen", side_effect=[BytesIO(b"moss"), BytesIO(b"cam+")]) as fetch,
        patch.object(moss, "self_test") as check,
    ):
        models.deploy_moss_asr(print)
        assert [call.args[0].full_url for call in fetch.call_args_list] == [
            models._URL, downloads._RELEASES + models.CAMPPLUS_PACKAGE[0],
        ]
        assert models.moss_asr_installed(verify=True)
        assert set(tmp_path.iterdir()) == {weights, speaker}
        fetch.reset_mock()
        models.deploy_moss_asr(print)
        fetch.assert_not_called()
        assert check.call_count == 2


@pytest.mark.parametrize("payload", [b"bad!", b"mos", b"moss!", b"moss"])
def test_invalid_or_cancelled_download_keeps_previous_file(tmp_path, monkeypatch, payload):
    weights, speaker = _tiny_models(tmp_path, monkeypatch)
    weights.write_bytes(b"old!")
    speaker.write_bytes(b"cam+")

    def progress(message):
        if message.endswith("%"):
            assert weights.read_bytes() == b"old!"
            if payload == b"moss":
                raise InterruptedError("cancel")

    error = InterruptedError if payload == b"moss" else RuntimeError
    with (
        patch.object(downloads, "urlopen", return_value=BytesIO(payload)),
        patch.object(moss, "self_test") as check,
        pytest.raises(error),
    ):
        models.deploy_moss_asr(progress)
    check.assert_not_called()
    assert weights.read_bytes() == b"old!" and speaker.read_bytes() == b"cam+"
    assert set(tmp_path.iterdir()) == {weights, speaker}


@pytest.mark.parametrize(("supported", "message"), [(False, "AVX2"), (True, "运行库")])
def test_unsupported_cpu_or_bad_runtime_rejected_before_download(tmp_path, monkeypatch, supported, message):
    monkeypatch.setattr(models, "_supported", lambda: supported)
    monkeypatch.setattr(models, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(models, "_model_dir", lambda: tmp_path / "models")
    (tmp_path / "transcribe.dll").write_bytes(b"truncated")
    assert not models.moss_asr_installed(verify=True)
    with patch.object(downloads, "urlopen") as fetch, pytest.raises(RuntimeError, match=message):
        models.deploy_moss_asr(print)
    fetch.assert_not_called()
    assert not (tmp_path / "models").exists()
