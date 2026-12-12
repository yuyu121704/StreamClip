"""Local fingerprinting and anonymous NetEase song metadata lookups."""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen


@dataclass(frozen=True)
class SongMatch:
    song_id: int
    title: str
    artist: str
    duration: float | None
    offset: float | None  # Provider's startTime, in seconds.
    score: float | None


class NeteaseError(RuntimeError):
    """Extraction, recognizer or provider failure, distinct from a no-match."""


def _nonnegative_number(value: object) -> float | None:
    if type(value) in (int, float) and 0 <= value <= 2**53:
        return float(value)
    return None


def _parse_match(payload: object) -> SongMatch | None:
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise NeteaseError("网易云识曲服务返回异常状态")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise NeteaseError("网易云识曲服务返回的数据格式异常")
    results = data.get("result")
    if results is None or results == []:
        return None
    if not isinstance(results, list):
        raise NeteaseError("网易云识曲结果格式异常")
    for result in results:
        song = result.get("song") if isinstance(result, dict) else None
        if not isinstance(song, dict):
            continue
        song_id, title = song.get("id"), song.get("name")
        if type(song_id) is not int or song_id < 1 or not isinstance(title, str) or not title.strip():
            continue
        artists = song.get("artists")
        names = []
        if isinstance(artists, list):
            for artist in artists:
                name = artist.get("name") if isinstance(artist, dict) else None
                if isinstance(name, str) and name.strip():
                    names.append(name.strip())
        duration = _nonnegative_number(song.get("duration"))
        offset = _nonnegative_number(result.get("startTime"))
        return SongMatch(song_id, title.strip(), " / ".join(names),
                         duration / 1000 if duration else None,
                         offset / 1000 if offset is not None else None,
                         _nonnegative_number(result.get("score", song.get("score"))))
    raise NeteaseError("网易云识曲结果缺少曲目标识")


class NeteaseClient:
    def __init__(self, ffmpeg: str | Path, recognizer: str | Path | None = None, *,
                 temp_dir: str | Path | None = None):
        self.ffmpeg = str(ffmpeg)
        self.recognizer = Path(recognizer) if recognizer is not None else (
            Path(__file__).resolve().parent / "tools" / "ncmrecognize.exe")
        self.temp_dir = Path(temp_dir) if temp_dir is not None else None

    def recognize(self, media_path: str | Path, start: float, end: float) -> SongMatch | None:
        if not (math.isfinite(start) and math.isfinite(end) and start >= 0 and end - start >= 2):
            raise ValueError("网易云识曲需要至少 2 秒的有效音频区间")
        if not self.recognizer.is_file():
            raise NeteaseError("找不到网易云识曲组件 ncmrecognize.exe")
        try:
            if self.temp_dir is not None:
                self.temp_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="streamclip-song-", dir=self.temp_dir) as temporary:
                wav = Path(temporary) / "sample.wav"
                self._run([
                    self.ffmpeg, "-v", "error", "-nostdin", "-ss", str(start),
                    "-i", str(Path(media_path).resolve()), "-t", str(min(16.0, end - start)),
                    "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav),
                ], "提取识曲音频", 20)
                if not wav.is_file() or wav.stat().st_size < 64_000:
                    raise NeteaseError("录播在此时间区间没有足够的识曲音频")
                raw = self._run([str(self.recognizer.resolve()), str(wav)], "网易云识曲", 25)
        except OSError as exc:
            raise NeteaseError("无法读取或暂存识曲音频") from exc
        try:
            return _parse_match(json.loads(raw))
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise NeteaseError("无法读取网易云识曲结果") from exc

    @staticmethod
    def _run(args: list[str], action: str, timeout: int) -> bytes:
        try:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise NeteaseError(f"{action}超时") from exc
        except OSError as exc:
            raise NeteaseError(f"无法启动{action}组件") from exc
        if result.returncode:
            raise NeteaseError(f"{action}失败")
        return result.stdout

    @staticmethod
    def lyrics(song_id: int) -> str:
        if type(song_id) is not int or song_id < 1:
            raise ValueError("网易云歌曲 ID 无效")
        query = urlencode({"id": song_id, "lv": 1})
        try:
            with urlopen(f"https://interface.music.163.com/api/song/lyric?{query}", timeout=12) as response:
                payload = json.loads(response.read(1024 * 1024))
        except (OSError, json.JSONDecodeError, UnicodeError) as exc:
            raise NeteaseError("网易云歌词获取失败") from exc
        if not isinstance(payload, dict) or payload.get("code") != 200:
            raise NeteaseError("网易云歌词服务返回异常状态")
        lrc = payload.get("lrc")
        if lrc is None:
            return ""
        if not isinstance(lrc, dict) or not isinstance(lrc.get("lyric"), str):
            raise NeteaseError("网易云歌词格式异常")
        return lrc["lyric"]
