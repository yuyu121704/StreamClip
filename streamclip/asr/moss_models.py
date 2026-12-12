"""Install pinned MOSS weights beside StreamClip. The CPU library ships with the app."""
from __future__ import annotations

from collections.abc import Callable
import ctypes
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from streamclip.asr.local import _model_dir
from streamclip.common import _sha256_file
from tools.prepare_song_models import CAMPPLUS_PACKAGE, download_model, prepare_song_models


_NAME = "MOSS-Transcribe-Diarize-Q5_K_M.gguf"
_URL = ("https://huggingface.co/handy-computer/MOSS-Transcribe-Diarize-gguf/resolve/"
        "5780e665a3eb60694e0402ed25b6775ee587681b/" + _NAME)
_SIZE = 700314304
_HASH = "1f492eaf6ab449dfa44726b072bef0268f2c0b71055576ef53c2f91bd9d47df2"
_DLL_HASH = "79e521bfa1c2d044658adb6c2482c9ab22b9dbcbfa98f2e752d08caccd5e26e2"


def runtime_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "tools" / "moss-runtime"


def model_path() -> Path:
    return _model_dir() / _NAME


def _valid(path: Path, size: int, digest: str, verify: bool) -> bool:
    try:
        return path.is_file() and path.stat().st_size == size and (not verify or _sha256_file(path) == digest)
    except OSError:
        return False


def _supported() -> bool:
    # The Windows x64 build targets AVX2. Reject unsupported CPUs before loading any native code.
    return sys.platform == "win32" and sys.maxsize > 2**32 and bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(40))


def _runtime_ok(verify: bool) -> bool:
    return _valid(runtime_dir() / "transcribe.dll", 4043264, _DLL_HASH, verify)


def _speaker_ok(verify: bool) -> bool:
    _, size, digest, files = CAMPPLUS_PACKAGE
    return _valid(_model_dir() / files[0][1], size, digest, verify)


def moss_asr_installed(*, verify: bool = False) -> bool:
    return (_supported() and _runtime_ok(verify) and _speaker_ok(verify)
            and _valid(model_path(), _SIZE, _HASH, verify))


def deploy_moss_asr(progress: Callable[[str], None]) -> None:
    if not _supported():
        raise RuntimeError("MOSS 需要支持 AVX2 的 64 位 Windows 电脑。可选择本地 Paraformer 或阿里云。")
    if not _runtime_ok(True):
        raise RuntimeError("MOSS 运行库缺失或校验失败，请修复 StreamClip 程序。")
    root = _model_dir()
    root.mkdir(parents=True, exist_ok=True)
    progress("正在校验 MOSS 语音模型…")
    # Cache directly at the destination. Only a complete, hash-verified temporary file replaces it.
    download_model(_URL, _SIZE, _HASH, root, progress)
    if not _speaker_ok(True):
        with TemporaryDirectory(prefix="moss-speaker-", dir=root) as cache:
            prepare_song_models(root, Path(cache), progress, packages=(CAMPPLUS_PACKAGE,))
    progress("正在测试 MOSS 本地识别…")
    from streamclip.asr.moss import self_test
    self_test(progress)
