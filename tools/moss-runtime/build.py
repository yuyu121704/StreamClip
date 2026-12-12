"""Rebuild the pinned Windows x64 runtime in an MSVC developer shell (see docs/development.md)."""
import argparse
from hashlib import file_digest
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1]))
from streamclip.asr.moss_models import _DLL_HASH, _runtime_ok  # noqa: E402

SOURCE = "https://codeload.github.com/handy-computer/transcribe.cpp/tar.gz/refs/tags/v0.6.0"
SHA256 = "ae169b69f2406878d61401c2779f7ba33e7de9328b6703362add4aabfcb28253"


def verify(path, expected):
    with path.open("rb") as file:
        actual = file_digest(file, "sha256").hexdigest()
    if actual != expected:
        raise SystemExit(f"Unexpected SHA-256 for {path.name}: {actual}")


def build(cache: Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    package = cache / "src.tar.gz"
    with tempfile.TemporaryDirectory(dir=cache) as directory:
        work = Path(directory)
        if not package.exists():
            partial = work / "source.part"
            with urlopen(SOURCE, timeout=120) as source, partial.open("wb") as f:
                shutil.copyfileobj(source, f)
            verify(partial, SHA256)
            partial.replace(package)
        verify(package, SHA256)
        with tarfile.open(package) as archive:
            archive.extractall(work, filter="data")
        src = work / "transcribe.cpp-0.6.0"
        subprocess.run(["git", "apply", str(ROOT / "low-memory.patch")], check=True, cwd=src)
        env = dict(os.environ, CL=f"/utf-8 /Brepro /d1trimfile:{src}\\", TEMP=directory, TMP=directory, TMPDIR=directory)
        out = work / "bin"
        subprocess.run([
            "cmake", "-S", src, "-B", out, "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_SHARED_LINKER_FLAGS=/Brepro", "-DTRANSCRIBE_BUILD_TESTS=OFF",
            "-DTRANSCRIBE_BUILD_EXAMPLES=OFF", "-DTRANSCRIBE_BUILD_SHARED=ON", "-DTRANSCRIBE_INSTALL=OFF",
            "-DGGML_NATIVE=OFF", "-DGGML_AVX=ON", "-DGGML_AVX2=ON", "-DGGML_FMA=ON",
            "-DGGML_F16C=ON", "-DGGML_BMI2=ON", "-DGGML_AVX512=OFF", "-DGGML_OPENMP=OFF", "-DGGML_CCACHE=OFF",
        ], check=True, env=env, cwd=work)
        subprocess.run(["cmake", "--build", out, "--target", "transcribe"], check=True, env=env, cwd=work)
        dll = out / "bin/transcribe.dll"
        verify(dll, _DLL_HASH)
        if not _runtime_ok(True):
            with tempfile.NamedTemporaryFile(dir=ROOT, delete=False) as f:
                stage = Path(f.name)
            try:
                shutil.copyfile(dll, stage)
                stage.replace(ROOT / "transcribe.dll")
            finally:
                stage.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    build(parser.parse_args().cache.resolve())
