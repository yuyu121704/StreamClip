"""Install the exact upstream models used for local song clipping."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path
import shutil
import tarfile
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen


_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
_CED = "sherpa-onnx-ced-mini-audio-tagging-2024-04-19"
_SENSEVOICE = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
SENSEVOICE_PACKAGE = (
    f"asr-models/{_SENSEVOICE}.tar.bz2", 163002883,
    "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e",
    (
        (f"{_SENSEVOICE}/model.int8.onnx", "sensevoice.int8.onnx"),
        (f"{_SENSEVOICE}/tokens.txt", "sensevoice.tokens.txt"),
        (f"{_SENSEVOICE}/LICENSE", "SenseVoice-LICENSE.txt"),
    ),
)
CAMPPLUS_PACKAGE = (
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx", 28281165,
    "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
    (("", "campplus.onnx"),),
)
_PACKAGES = (
    (
        f"audio-tagging-models/{_CED}.tar.bz2", 47658399,
        "bec8bfa0af2c20ec3a9e7c6dd6c92d0fb6e96d6b25370ebe7a48e7283a60a02c",
        (
            (f"{_CED}/model.int8.onnx", "ced-mini.int8.onnx"),
            (f"{_CED}/class_labels_indices.csv", "class_labels_indices.csv"),
        ),
    ),
    CAMPPLUS_PACKAGE,
    SENSEVOICE_PACKAGE,
)


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


@contextmanager
def _temporary_path(directory: Path) -> Iterator[Path]:
    with NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as handle:
        path = Path(handle.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def download_model(
    asset: str, size: int, digest: str, cache_dir: Path, progress: Callable[[str], None],
) -> Path:
    name = asset.rsplit("/", 1)[-1]
    cached = cache_dir / name
    if cached.is_file() and cached.stat().st_size == size and _sha256(cached) == digest:
        progress(f"使用已校验的下载缓存 {name}")
        return cached
    progress(f"开始下载 {name}（{size / 1024**2:.1f} MiB）")
    with _temporary_path(cache_dir) as partial:
        url = asset if asset.startswith("https://") else _RELEASES + asset
        request = Request(url, headers={"User-Agent": "StreamClip model installer"})
        with urlopen(request, timeout=60) as source, partial.open("wb") as target:
            received = 0
            displayed = -10
            while chunk := source.read(1024 * 1024):
                received += len(chunk)
                if received > size:
                    raise RuntimeError(f"{name} 大于上游预期大小")
                target.write(chunk)
                percent = received * 100 // size
                if percent >= displayed + 10 or percent == 100:
                    progress(f"{name} {percent}%")
                    displayed = percent
        if received != size or _sha256(partial) != digest:
            raise RuntimeError(f"{name} 下载不完整或 SHA-256 校验失败")
        partial.replace(cached)
    return cached


def prepare_song_models(
    model_dir: Path, cache_dir: Path, progress: Callable[[str], None] = print,
    *, packages: tuple = _PACKAGES,
) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    for asset, size, digest, files in packages:
        archive_path = download_model(asset, size, digest, cache_dir, progress)
        if not files[0][0]:
            with _temporary_path(model_dir) as temporary:
                shutil.copyfile(archive_path, temporary)
                temporary.replace(model_dir / files[0][1])
            continue
        # Only copy the pinned package members. Upstream sample audio and scripts are not installed.
        progress(f"正在解压 {archive_path.name}…")
        with tarfile.open(archive_path, "r|bz2") as archive:
            pending = dict(files)
            for member in archive:
                destination = pending.pop(member.name, None)
                if destination is None:
                    continue
                if not member.isfile():
                    raise RuntimeError(f"{member.name} 不是预期的模型文件")
                with _temporary_path(model_dir) as temporary:
                    with archive.extractfile(member) as source, temporary.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    temporary.replace(model_dir / destination)
                if not pending:
                    break
            if pending:
                raise RuntimeError(f"{archive_path.name} 缺少预期模型文件")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=Path(__file__).resolve().parent / "song-models")
    parser.add_argument("--cache-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        prepare_song_models(args.model_dir, args.cache_dir, lambda message: print(message, flush=True))
        print(f"歌切模型已准备到 {args.model_dir.resolve()}")
    except (OSError, RuntimeError, tarfile.TarError) as error:
        parser.exit(1, f"准备歌切模型失败：{error}\n")
